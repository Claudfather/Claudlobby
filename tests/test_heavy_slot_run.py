"""The heavy-job slot itself (#1686): the wrapper that holds the host lock
while a heavy job runs, the record it leaves, and the one-line status door.

Driven through the real wrapper, executed by its path as the rewritten command
executes it (so the execute bit and the shebang are pinned too), with a stub
`pytest` that records that it ran and waits for a file. Every test gets its own
slot directory (HEAVY_SLOT_DIR) and writes its events to a file
(HEAVY_SLOT_EVENTS_FILE), so nothing here reaches the host's slots or plane.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import constructed_env, load_lib_module, read_fleet_events
from tests.test_plane_events_door import _serving

EX_REFUSED = 80  # the wrapper refused the run and started nothing (#3280)

REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "claudlobby/_runtime_scripts" / "heavy-slot.py"
LINUX = sys.platform.startswith("linux")  # where /proc gives a process's PSS

# The stub job: records that it ran (and who, in STUB_LOG), traps TERM, sleeps
# or waits for a file when asked, exits with a chosen code.
STUB = """#!/bin/bash
trap 'touch "$STUB_DIR/term"; exit 143' TERM
touch "$STUB_DIR/ran.$$"
if [ -n "${STUB_LOG:-}" ]; then echo "${STUB_WHO:-?} start" >> "$STUB_LOG"; fi
if [ -n "${STUB_SLEEP:-}" ]; then sleep "$STUB_SLEEP"; fi
if [ -n "${STUB_WAIT:-}" ]; then
  # Nobody waits for a job whose wrapper was killed: it also ends without its folder, or after two minutes.
  while [ ! -e "$STUB_WAIT" ] && [ -d "$STUB_DIR" ] && [ "$SECONDS" -lt 120 ]; do sleep 0.05; done
fi
exit "${STUB_RC:-0}"
"""


@pytest.fixture()
def se(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "pytest"
    stub.write_text(STUB)
    stub.chmod(0o755)
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal: 67108864 kB\nMemAvailable: 67108864 kB\n")
    (proc / "loadavg").write_text("1.00 1.00 1.00 1/100 42\n")
    env = constructed_env(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        HEAVY_SLOT_PROC=proc,
        HEAVY_SLOT_DIR=tmp_path / "state",
        HEAVY_SLOT_EVENTS_FILE=tmp_path / "events.jsonl",
        HEAVY_SLOT_BOOT_ID="this-boot",
        FLEET_NAME="testfleet",
        BOT_ID="alpha",
        STUB_DIR=tmp_path,
        PLANE_EMIT_DISABLED="1",
        TZ="UTC",
    )
    ns = SimpleNamespace(
        env=env,
        tmp=tmp_path,
        state=tmp_path / "state",
        events=tmp_path / "events.jsonl",
    )
    yield ns
    # never leave a stub waiting behind a test
    (tmp_path / "release").touch()
    (tmp_path / "never").touch()


def _env(se, **extra) -> dict:
    return {**se.env, **{k: str(v) for k, v in extra.items()}}


def _run(se, *argv, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(WRAPPER), "run", "--", *argv],
        env=_env(se, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _start(se, *argv, **extra) -> subprocess.Popen:
    return subprocess.Popen(
        [str(WRAPPER), "run", "--", *argv],
        env=_env(se, **extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _status(se, *args, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(WRAPPER), "status", *args],
        env=_env(se, **extra),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _wait_for(pred, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _ran(where: Path) -> list[Path]:
    return sorted(where.glob("ran.*"))


def _record(se, slot: int = 0) -> dict:
    """The slot's record, read as the module's own _read reads it (#2125): an
    empty or half-written file is no record yet. _acquire creates the file
    empty before its first record is written, so a poll can land between."""
    try:
        rec = json.loads((se.state / f"slot-{slot}.lock").read_text() or "{}")
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) else {}


def _events(se) -> list[dict]:
    if not se.events.exists():
        return []
    return [json.loads(line) for line in se.events.read_text().splitlines() if line]


def _hold(se, **extra) -> subprocess.Popen:
    """A holder: the stub job, waiting on `release`, already running."""
    stub_dir = Path(extra.pop("STUB_DIR", se.tmp))
    p = _start(
        se, "pytest", "-q", STUB_WAIT=se.tmp / "release", STUB_DIR=stub_dir, **extra
    )
    _wait_for(lambda: _ran(stub_dir))
    return p


def _release(se, p: subprocess.Popen) -> int:
    """Let the held stub job end: its wrapper's exit code. The wrapper waits for
    its end row first, and through the real door that takes as long as the door."""
    (se.tmp / "release").touch()
    return p.wait(60)


def _age(se, seconds: float, bots=(), release: bool = False) -> None:
    """Move the named bots' tickets, and with `release` the slot's last release,
    `seconds` into the past, as if that long had gone by with nobody calling."""
    queue = se.state / "queue.lock"
    q = json.loads(queue.read_text())
    for t in q["tickets"]:
        if t["bot"] in bots:
            t["since"] -= seconds
            t["seen"] -= seconds
    queue.write_text(json.dumps(q))
    if release:
        rec = _record(se)
        rec["released_epoch"] -= seconds
        (se.state / "slot-0.lock").write_text(json.dumps(rec))


class TestTheSlot:
    def test_the_holder_is_recorded_while_the_job_runs(self, se):
        p = _hold(se)
        rec = _record(se)
        assert rec["state"] == "held"
        assert (rec["fleet"], rec["bot"]) == ("testfleet", "alpha")
        assert rec["shape"] == "pytest -q" and "command" not in rec
        assert rec["pid"] == p.pid and rec["slot"] == 0
        assert rec["boot_id"] == "this-boot" and rec["started_at"].endswith("Z")
        (se.tmp / "release").touch()
        assert p.wait(15) == 0

    def test_the_release_is_recorded_with_the_exit_code(self, se):
        assert _run(se, "pytest", STUB_RC=3).returncode == 3
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 3
        assert rec["released_at"].endswith("Z") and rec["duration_s"] >= 0

    def test_a_job_that_exits_2_is_told_apart_from_a_refusal(self, se):
        # #3280: a job's own 2 passes through; a refusal that starts nothing is EX_REFUSED.
        assert _run(se, "pytest", STUB_RC=2).returncode == 2
        assert _record(se)["exit"] == 2
        assert _run(se, "ls").returncode == EX_REFUSED
        assert EX_REFUSED != 2

    def test_a_type_check_takes_the_slot_when_asked(self, se):
        # #2043: the hook sends none. Asked for, one runs as every plain run does.
        (se.tmp / "bin" / "tsc").write_text(STUB)
        (se.tmp / "bin" / "tsc").chmod(0o755)
        first, second = se.tmp / "first", se.tmp / "second"
        first.mkdir()
        second.mkdir()
        assert _run(se, "tsc", "--noEmit", "src/a.ts", STUB_RC=2, STUB_DIR=first).returncode == 2
        assert len(_ran(first)) == 1
        rec = _record(se)
        assert (rec["state"], rec["exit"], rec["shape"]) == ("released", 2, "tsc --noEmit")
        p = _hold(se)
        r = _run(se, "tsc", "--noEmit", BOT_ID="beta", STUB_DIR=second)
        assert r.returncode == 75 and _ran(second) == []
        assert _release(se, p) == 0

    def test_a_second_job_is_refused_naming_the_holder(self, se):
        p = _hold(se)
        second = se.tmp / "second"
        second.mkdir()
        r = _run(se, "pytest", BOT_ID="beta", STUB_DIR=second)
        assert r.returncode == 75
        assert "NOT RUN" in r.stderr and "(1 of 1)" in r.stderr
        assert "testfleet/alpha" in r.stderr and "pytest" in r.stderr
        assert "pytest -q" not in r.stderr  # the refusal names the tool, never the command
        assert _ran(second) == []  # the refused job never started
        (se.tmp / "release").touch()
        p.wait(15)

    def test_a_killed_holder_frees_the_slot_at_once(self, se):
        # The kernel drops the lock with its holder, so nothing can wedge the
        # slot; the job it orphans keeps running WITHOUT the slot, which shows
        # the lock belongs to the wrapper, never to the job's own processes.
        p = _start(se, "pytest", STUB_WAIT=se.tmp / "never")
        _wait_for(lambda: _ran(se.tmp))
        p.kill()
        p.wait(15)
        other = se.tmp / "other"
        other.mkdir()
        r = _run(se, "pytest", STUB_DIR=other)
        assert r.returncode == 0 and _ran(other)
        (ev,) = [e for e in _events(se) if e["type"] == "heavy_slot_unreleased"]
        assert ev["data"]["across_reset"] is False
        assert ev["data"]["previous"]["pid"] == p.pid

    def test_an_unreleased_hold_from_an_earlier_boot_is_reset_evidence(self, se):
        # #1644: what was running when the host reset. The record survives the
        # reset on disk; the next holder reports it before overwriting it.
        se.state.mkdir(parents=True)
        (se.state / "slot-0.lock").write_text(
            json.dumps(
                {
                    "v": 1,
                    "slot": 0,
                    "state": "held",
                    "fleet": "f",
                    "bot": "b",
                    "command": "npm ci",
                    "pid": 999999,
                    "boot_id": "an-earlier-boot",
                    "started_at": "2026-09-29T14:30:00Z",
                }
            )
        )
        assert _run(se, "pytest").returncode == 0
        (ev,) = [e for e in _events(se) if e["type"] == "heavy_slot_unreleased"]
        assert ev["data"]["across_reset"] is True
        assert ev["data"]["previous"]["shape"] == "npm ci"
        assert _record(se)["state"] == "released"

    def test_two_slots_admit_two_holders_and_refuse_a_third(self, se):
        se.state.mkdir(parents=True)
        (se.state / "slots").write_text("2\n")
        a, b = se.tmp / "a", se.tmp / "b"
        a.mkdir()
        b.mkdir()
        p1 = _hold(se, STUB_DIR=a)
        p2 = _hold(se, STUB_DIR=b, BOT_ID="beta")
        r = _run(se, "pytest", BOT_ID="gamma")
        assert r.returncode == 75 and "(2 of 2)" in r.stderr
        assert "testfleet/alpha" in r.stderr and "testfleet/beta" in r.stderr
        (se.tmp / "release").touch()
        p1.wait(15)
        p2.wait(15)

    def test_a_signal_reaches_the_job_and_the_release_is_still_recorded(self, se):
        p = _start(se, "pytest", STUB_WAIT=se.tmp / "never")
        _wait_for(lambda: _ran(se.tmp))
        p.send_signal(signal.SIGTERM)
        rc = p.wait(15)
        assert (se.tmp / "term").exists()
        assert rc in (143, -signal.SIGTERM)
        assert _record(se)["state"] == "released"

    def test_a_signal_before_the_job_starts_is_still_forwarded_and_released(self, se):
        # The wrapper holds the slot from the moment it writes the record, so a
        # TERM from then on must reach the job and leave a release. Found at
        # load 18: with the handler installed after the job started, a TERM in
        # between killed the wrapper outright. Block the acquired event in a FIFO
        # until the test has sent TERM, before the wrapper can start the job.
        os.mkfifo(se.events)
        p = _start(se, "pytest", STUB_WAIT=se.tmp / "never")
        _wait_for(lambda: (se.state / "slot-0.lock").exists()
                  and _record(se).get("state") == "held")
        p.send_signal(signal.SIGTERM)
        reader = os.open(se.events, os.O_RDONLY | os.O_NONBLOCK)
        try:
            rc = p.wait(15)
        finally:
            os.close(reader)
        assert rc in (143, -signal.SIGTERM)
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 143

    def test_a_job_killed_by_sigkill_ends_the_wrapper_by_sigkill_after_its_release(self, se):
        # SIGKILL's action is always the default and the kernel refuses to set
        # it, so the wrapper ends as its job did, by SIGKILL (137 to a shell),
        # with no traceback and the release already written.
        p = _start(se, "pytest", STUB_WAIT=se.tmp / "never")
        (ran,) = _wait_for(lambda: _ran(se.tmp))
        os.kill(int(ran.name.split(".", 1)[1]), signal.SIGKILL)
        _, err = p.communicate(timeout=15)
        assert p.returncode == -signal.SIGKILL
        assert "Traceback" not in err
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 137

    def test_a_command_that_is_not_found_is_released_with_127(self, se):
        r = _run(se, str(se.tmp / "missing" / "pytest"))
        assert r.returncode == 127
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 127

    @pytest.mark.parametrize("err", [errno.ENOEXEC, errno.ENOTDIR],
                             ids=["not-a-program", "through-a-file"])
    def test_a_command_that_cannot_be_executed_is_released_with_126(self, se, err):
        # Any other failure to execute it than not found or not permitted: a file that is
        # not a program (Errno 8), a path that runs through a file (Errno 20). Each exits 126
        # with its reason and no traceback, and the slot's record reads released.
        if err == errno.ENOEXEC:
            cmd = se.tmp / "not-a-program" / "pytest"
            cmd.parent.mkdir()
            cmd.write_text("this file is not a program\n")
            cmd.chmod(0o755)
        else:
            (se.tmp / "a-file").write_text("")
            cmd = se.tmp / "a-file" / "pytest"
        r = _run(se, str(cmd))
        assert r.returncode == 126, (r.returncode, r.stderr)
        assert os.strerror(err) in r.stderr and "Traceback" not in r.stderr, r.stderr
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 126

    def test_the_wrapper_runs_only_heavy_jobs(self, se):
        r = _run(se, "ls")
        assert r.returncode == EX_REFUSED and "`ls` is not on the slot's list of heavy jobs" in r.stderr
        assert r.stderr.startswith("heavy-slot: NOT RUN: ")
        (refused,) = [e for e in _events(se) if e["type"] == "heavy_slot_refused"]
        assert refused["data"]["where"] == "family" and refused["data"]["shape"] == "ls"
        assert not (se.state / "slot-0.lock").exists()

    def test_a_run_without_a_data_root_is_refused_before_any_job_starts(self, se):
        # #3280: no HEAVY_SLOT_DIR and no absolute CLAUDLOBBY_ROOT: refused, nothing written.
        env = {k: v for k, v in se.env.items()
               if k not in ("HEAVY_SLOT_DIR", "CLAUDLOBBY_ROOT")}
        r = subprocess.run([str(WRAPPER), "run", "--", "pytest"], env=env,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == EX_REFUSED and "CLAUDLOBBY_ROOT" in r.stderr, r.stderr
        assert _ran(se.tmp) == []
        assert not (WRAPPER.parent.parent / "state" / "heavy-slot").exists()

    def test_a_run_with_no_command_is_refused_before_any_job_starts(self, se):
        # #3280: nothing after `run`, or nothing after its `--`: the usage line, EX_REFUSED,
        # and no slot taken.
        for argv in (["run"], ["run", "--"]):
            r = subprocess.run([str(WRAPPER), *argv], env=se.env, capture_output=True,
                               text=True, timeout=60)
            assert r.returncode == EX_REFUSED, (argv, r.returncode, r.stderr)
            assert r.stderr.startswith("usage: heavy-slot.py run "), (argv, r.stderr)
        assert not (se.state / "slot-0.lock").exists()


class TestTheRecord:
    def test_a_poll_between_the_lock_and_its_record_reads_no_record_yet(self, se):
        """_acquire creates the lock file empty before its first record is written,
        so a poll can read it in between (#2125). CI hit an empty record once, in
        the held-slot poll (run 37104705081: JSONDecodeError). The tests read it
        as the module's own _read does, as no record yet, and poll on."""
        lock = se.state / "slot-0.lock"
        lock.parent.mkdir(parents=True)
        lock.write_text("")  # created by _acquire, not yet written
        assert _record(se) == {}
        lock.write_text('{"state": "he')  # caught mid-write
        assert _record(se) == {}
        lock.write_text("")
        reads = []

        def poll():
            reads.append(_record(se))
            if len(reads) == 2:  # the wrapper's write lands
                lock.write_text(json.dumps({"state": "held"}) + "\n")
            return reads[-1].get("state") == "held"

        _wait_for(poll)
        assert reads == [{}, {}, {"state": "held"}]

    def test_acquire_and_release_are_events(self, se):
        _run(se, "pytest", "-q")
        acquired, released = _events(se)
        assert acquired["type"] == "heavy_slot_acquired"
        assert (
            acquired["data"]["shape"] == "pytest -q" and acquired["data"]["slot"] == 0
        )
        assert released["type"] == "heavy_slot_released"
        assert released["data"]["exit"] == 0

    def test_a_refusal_is_an_event_naming_the_holders(self, se):
        p = _hold(se)
        _run(se, "pytest", BOT_ID="beta")
        (ev,) = [e for e in _events(se) if e["type"] == "heavy_slot_refused"]
        assert ev["data"]["shape"] == "pytest"
        assert [(h["fleet"], h["bot"]) for h in ev["data"]["holders"]] == [
            ("testfleet", "alpha")
        ]
        (se.tmp / "release").touch()
        p.wait(15)


class TestStatus:
    def test_a_slot_never_used(self, se):
        r = _status(se)
        assert r.returncode == 0 and "slot 0: free — never used" in r.stdout

    def test_a_held_slot_names_its_holder(self, se):
        p = _hold(se)
        out = _status(se).stdout
        assert "slot 0: HELD by testfleet/alpha" in out and "pytest -q" in out
        (se.tmp / "release").touch()
        p.wait(15)

    def test_a_released_slot_names_the_last_holder(self, se):
        _run(se, "pytest")
        out = _status(se).stdout
        assert "slot 0: free — last: testfleet/alpha" in out and "exit 0" in out

    def test_a_hold_that_spans_a_reset_says_so(self, se):
        se.state.mkdir(parents=True)
        (se.state / "slot-0.lock").write_text(
            json.dumps(
                {
                    "state": "held",
                    "fleet": "f",
                    "bot": "b",
                    "command": "npm ci",
                    "boot_id": "an-earlier-boot",
                    "started_at": "2026-09-29T14:30:00Z",
                }
            )
        )
        out = _status(se).stdout
        assert "NEVER RELEASED" in out and "host reset" in out

    def test_json(self, se):
        _run(se, "pytest")
        (slot,) = json.loads(_status(se, "--json").stdout)["slots"]
        assert slot["slot"] == 0 and slot["held"] is False
        assert slot["record"]["state"] == "released"

    def test_the_off_file_is_shown(self, se):
        se.state.mkdir(parents=True)
        (se.state / "disabled").touch()
        assert "DISABLED" in _status(se).stdout


# A driver that takes the slot again the moment it releases it: the wrapper's
# own cmd_run in a loop, in one process, so nothing but its own code runs
# between a release and the next take (#2124). A refused take is retried 20 ms
# later, faster than any waiter polls.
DRIVER = """
import importlib.util, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("heavy_slot", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
stop, rounds = Path(sys.argv[2]), 0
while not stop.exists() and rounds < 40:
    if m.cmd_run(["pytest"]) == 75:
        time.sleep(0.02)
    else:
        rounds += 1
"""


def _drive(se, log: Path, stop: Path) -> subprocess.Popen:
    """The back-to-back driver, testfleet/driver, its jobs 0.6 s each."""
    with open(se.tmp / "driver.err", "w") as err:
        return subprocess.Popen(
            [sys.executable, "-c", DRIVER, str(WRAPPER), str(stop)],
            env=_env(se, BOT_ID="driver", STUB_LOG=log, STUB_WHO="driver", STUB_SLEEP=0.6),
            stdout=subprocess.DEVNULL,
            stderr=err,
        )


class TestTheQueue:
    @pytest.mark.parametrize("fleet", ["otherfleet", "testfleet"],
                             ids=["another-fleet", "same-fleet"])
    def test_a_back_to_back_driver_no_longer_starves_a_polling_waiter(self, se, fleet):
        # The slot had no queue: whoever called flock first after a release won
        # it, so a driver that takes it again at once beat every waiter that
        # polls on a timer, of its own fleet or another (#2124). Now a refused
        # call takes a ticket, and the driver's next take waits behind it.
        log, stop = se.tmp / "starts.log", se.tmp / "stop"
        driver = _drive(se, log, stop)
        try:
            _wait_for(lambda: log.exists() and "driver start" in log.read_text())
            served, deadline = False, time.monotonic() + 10
            while time.monotonic() < deadline:
                r = _run(se, "pytest", FLEET_NAME=fleet, BOT_ID="waiter",
                         STUB_LOG=log, STUB_WHO="waiter")
                if r.returncode == 0:
                    served = True
                    break
                assert r.returncode == 75, r.stderr
                with log.open("a") as fh:
                    fh.write("waiter refused\n")
                time.sleep(0.25)
        finally:
            stop.touch()
            driver.wait(30)
        lines = log.read_text().splitlines()
        assert served, f"the waiter was never served while the driver ran: {lines}"
        if "waiter refused" in lines:
            # served at the first release after its first refusal: the driver
            # finishes at most the job it was running then
            waited = lines[lines.index("waiter refused"):lines.index("waiter start")]
            assert waited.count("driver start") <= 1, lines

    def test_the_next_turn_goes_to_another_fleet_before_an_older_ticket(self, se):
        p = _hold(se)  # testfleet/alpha
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        assert _run(se, "pytest", FLEET_NAME="otherfleet", BOT_ID="gamma").returncode == 75
        assert _release(se, p) == 0
        r = _run(se, "pytest", BOT_ID="beta")
        assert r.returncode == 75 and "another caller's turn" in r.stderr
        assert "otherfleet/gamma, waiting since" in r.stderr and "place 2 of 2" in r.stderr
        assert _run(se, "pytest", FLEET_NAME="otherfleet", BOT_ID="gamma").returncode == 0
        assert _run(se, "pytest", BOT_ID="beta").returncode == 0

    def test_within_one_fleet_a_free_slot_goes_to_the_oldest_ticket(self, se):
        p = _hold(se)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        assert _run(se, "pytest", BOT_ID="gamma").returncode == 75
        assert _release(se, p) == 0
        r = _run(se, "pytest", BOT_ID="gamma")
        assert r.returncode == 75 and "another caller's turn" in r.stderr
        assert "testfleet/beta, waiting since" in r.stderr and "place 2 of 2" in r.stderr
        assert _run(se, "pytest", BOT_ID="beta").returncode == 0
        assert _run(se, "pytest", BOT_ID="gamma").returncode == 0

    def test_nothing_expires_while_every_slot_is_held(self, se):
        p = _hold(se)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        _age(se, 3600, bots=("beta",))  # an hour silent, with the slot held throughout
        assert _release(se, p) == 0
        r = _run(se, "pytest")  # alpha's next take, at once
        assert r.returncode == 75 and "testfleet/beta, waiting since" in r.stderr
        assert _run(se, "pytest", BOT_ID="beta").returncode == 0

    def test_a_silent_waiter_is_dropped_once_a_slot_has_been_free_that_long(self, se):
        p = _hold(se)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        assert _release(se, p) == 0
        _age(se, 61, bots=("beta",), release=True)  # the slot free, and beta silent, 61 s
        r = _run(se, "pytest", HEAVY_SLOT_TICKET_IDLE_S=60)  # alpha's next take
        assert r.returncode == 0, r.stderr
        (ev,) = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_ticket_dropped"]
        assert (ev["ticket"]["bot"], ev["ticket"]["idle_s"]) == ("beta", 60)
        assert ev["silent_s"] >= 61

    def test_status_lists_the_queue_with_the_limit_beside_each_wait(self, se):
        p = _hold(se)
        _run(se, "pytest", BOT_ID="beta")
        _run(se, "pytest", FLEET_NAME="otherfleet", BOT_ID="gamma")
        lines = _status(se).stdout.splitlines()
        # served next: the other fleet's ticket, since the holder's fleet took the slot last
        assert "queue: 2 waiting, in the order they are served" in lines
        first, second = [x for x in lines if x.startswith("queue ")]
        assert first.startswith("queue 1: ticket ") and "otherfleet/gamma (pytest)" in first
        assert first.endswith("dropped after 3 min silent once a slot is free — next")
        assert second.startswith("queue 2: ticket ") and "testfleet/beta (pytest)" in second
        assert second.endswith("dropped after 3 min silent once a slot is free")
        st = json.loads(_status(se, "--json").stdout)
        assert (st["ticket_idle_s"], st["queue_off"], st["queue_lock_held"]) == (180, False, False)
        assert [(q["place"], q["fleet"], q["bot"], q["idle_s"]) for q in st["queue"]] == [
            (1, "otherfleet", "gamma", 180), (2, "testfleet", "beta", 180)]
        assert all(q["waited_s"] >= 0 for q in st["queue"])
        # the limit shown is the one the reader's environment sets
        other = _status(se, HEAVY_SLOT_TICKET_IDLE_S=90).stdout
        assert "dropped after 90 s silent once a slot is free" in other
        _release(se, p)

    def test_a_refusal_and_the_take_it_waited_for_carry_one_ticket(self, se):
        p = _hold(se)
        _run(se, "pytest", BOT_ID="beta")
        _release(se, p)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 0
        (refused,) = [e["data"]["ticket"] for e in _events(se) if e["type"] == "heavy_slot_refused"]
        takes = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_acquired"]
        assert (refused["bot"], refused["place"], refused["queued"]) == ("beta", 1, 1)
        assert "ticket" not in takes[0]  # alpha took a free slot nobody waited for
        assert takes[1]["ticket"]["n"] == refused["n"] and takes[1]["ticket"]["waited_s"] >= 0

    def test_each_release_says_how_long_its_run_waited_in_the_queue(self, se):
        """From its ticket's issue to its take, and no time for a run that took a
        free slot with no ticket (#1645)."""
        p = _hold(se)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        _age(se, 100, bots=("beta",))  # its ticket issued 100 s ago
        assert _release(se, p) == 0
        assert _run(se, "pytest", BOT_ID="beta").returncode == 0
        rows = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_released"]
        take = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_acquired"][-1]
        assert rows[0]["waited_s"] == 0  # alpha took a free slot nobody waited for
        assert 100 <= rows[1]["waited_s"] == take["ticket"]["waited_s"] < 160
        assert _record(se)["waited_s"] == rows[1]["waited_s"]

    def test_the_off_switch_decides_on_the_slot_alone(self, se):
        se.state.mkdir(parents=True)
        (se.state / "no-queue").touch()
        p = _hold(se)
        r = _run(se, "pytest", BOT_ID="beta")
        assert r.returncode == 75 and "ticket" not in r.stderr
        _release(se, p)
        assert _run(se, "pytest").returncode == 0  # alpha again: no turn is held for beta
        assert not (se.state / "queue.lock").exists()
        assert "QUEUE OFF" in _status(se).stdout
        # no refusal held a ticket, so no run's wait is known: it is left out (#1645)
        rows = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_released"]
        assert len(rows) == 2 and not any("waited_s" in r for r in rows)

    def test_a_queue_lock_nobody_releases_falls_back_to_the_slots_alone(self, se, hs, monkeypatch):
        # A stopped process holding the queue's lock must not stop every heavy
        # job: the decision goes on without the queue, and says why.
        se.state.mkdir(parents=True)
        fd = os.open(se.state / "queue.lock", os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        monkeypatch.setattr(hs, "QUEUE_LOCK_WAIT_S", 0.05)
        try:
            got, _slots, mine, order, why, read = hs._decide(se.state, 1, "pytest", take=False)
        finally:
            os.close(fd)
        assert (got, mine, order, read) == (True, None, [], False)
        assert hs._decide(se.state, 1, "pytest", take=False)[5] is True  # the lock free: read
        assert why == "queue.lock was not had within 0.05 s"

    def test_a_damaged_queue_file_is_an_empty_queue(self, se):
        se.state.mkdir(parents=True)
        (se.state / "queue.lock").write_text('{"next": "x", "tickets": [')
        assert _run(se, "pytest").returncode == 0


@pytest.fixture(scope="module")
def hs():
    return load_lib_module("heavy-slot")


T0 = 1_790_000_000.0  # any epoch: the decision reads differences only


def _held(at: float) -> list:
    return [(0, True, {"state": "held", "fleet": "testfleet", "bot": "driver",
                       "started_epoch": at})]


def _free(at: float) -> list:
    return [(0, False, {"state": "released", "fleet": "testfleet", "bot": "driver",
                        "started_epoch": at - 30, "released_epoch": at})]


class TestTheQueuesDecision:
    """take_turn and settle, the decision and the write-back both doors make, at
    the real constants: the clock is an argument here, so a 60 s retry costs no
    60 s of test time."""

    @staticmethod
    def _call(hs, q, me, slots, now):
        """One wrapper call by `me` at `now`: (whether it may take a slot, the
        bots whose tickets it dropped)."""
        may, mine, queued, order, dropped = hs.take_turn(q, slots, me, "pytest", now,
                                                         hs.TICKET_IDLE_S)
        hs.settle(q, order, mine, queued, may, True)
        return may, [t["bot"] for t, _ in dropped]

    @pytest.mark.parametrize("fleet", ["otherfleet", "testfleet"],
                             ids=["another-fleet", "same-fleet"])
    def test_a_waiter_retrying_every_60_s_keeps_its_place_while_a_driver_waits(self, hs, fleet):
        q = {"v": 1, "next": 1, "tickets": []}
        waiter, driver = (fleet, "waiter"), ("testfleet", "driver")
        # the driver holds the slot: the waiter's poll is refused and takes a ticket
        assert self._call(hs, q, waiter, _held(T0 - 5), T0) == (False, [])
        # the driver's job ends at T0+1; it tries again at once, then every 20 ms
        for dt in (1.0, 1.02, 30, 59.98):
            assert self._call(hs, q, driver, _free(T0 + 1), T0 + dt) == (False, [])
        # the waiter's next poll, 60 s after its last, takes the slot; the driver is next
        assert self._call(hs, q, waiter, _free(T0 + 1), T0 + 60) == (True, [])
        assert [t["bot"] for t in q["tickets"]] == ["driver"]

    def test_a_ticket_is_kept_180_s_after_a_slot_comes_free_and_no_longer(self, hs):
        assert hs.TICKET_IDLE_S == 180
        q = {"v": 1, "next": 1, "tickets": []}
        waiter, driver = ("otherfleet", "waiter"), ("testfleet", "driver")
        assert self._call(hs, q, waiter, _held(T0 - 5), T0) == (False, [])
        # however long the slot stays held, the ticket stands
        assert self._call(hs, q, driver, _held(T0 - 5), T0 + 3600) == (False, [])
        # the slot comes free at T0+3600, and the waiter stays silent from then on
        assert self._call(hs, q, driver, _free(T0 + 3600), T0 + 3780) == (False, [])
        assert self._call(hs, q, driver, _free(T0 + 3600), T0 + 3781) == (True, ["waiter"])

    def test_a_take_with_nobody_waiting_issues_no_ticket(self, hs):
        q = {"v": 1, "next": 1, "tickets": []}
        assert self._call(hs, q, ("testfleet", "alpha"), _free(T0), T0 + 1) == (True, [])
        assert q == {"v": 1, "next": 1, "tickets": []}  # so the wrapper writes nothing


class TestOnThePlane:
    def test_tickets_reach_the_plane_through_the_real_door(self, se, tmp_path, scratch_plane_env):
        """The other tests read the events file seam; this drives the wrapper's
        real door, emit_fleet_event, into a served scratch plane (#2124): a
        refusal and the take it waited for carry one ticket, and a dropped ticket
        lands as a registered notice."""
        root = tmp_path / "root"
        bot = root / "runtime" / "bots" / "tbot"
        bot.mkdir(parents=True)
        env = {k: v for k, v in se.env.items() if k != "HEAVY_SLOT_EVENTS_FILE"}
        # a cold emit is reaped at its 10 s bound under load; this test is about
        # what lands, not how fast
        env.update(BOT_DIR=str(bot), FLEET_EVENT_EMIT_TIMEOUT_S="60",
                   **scratch_plane_env(root, initialize=True))

        def run(bot_id: str) -> int:
            return subprocess.run([str(WRAPPER), "run", "--", "pytest"],
                                  env={**env, "BOT_ID": bot_id},
                                  capture_output=True, text=True, timeout=60).returncode

        def heavy_rows() -> list:
            try:
                rows = [json.loads(x) for x in read_fleet_events(root).splitlines()]
            except AssertionError:  # a detached emit not committed yet
                return []
            return [r for r in rows if r["source"] == "heavy-slot"]

        with _serving(root, scratch_plane_env) as sock:
            env["PLANE_SOCKET"] = str(sock)
            holder = subprocess.Popen([str(WRAPPER), "run", "--", "pytest"],
                                      env={**env, "BOT_ID": "alpha",
                                           "STUB_WAIT": str(se.tmp / "release")})
            _wait_for(lambda: _ran(se.tmp))
            assert (run("beta"), run("gamma")) == (75, 75)
            assert _release(se, holder) == 0
            assert run("beta") == 0
            _age(se, 3600, bots=("gamma",), release=True)  # gamma silent an hour, the slot free
            assert run("alpha") == 0
            # nine events: three takes and their releases, two refusals, one drop
            deadline = time.monotonic() + 30
            while len(rows := heavy_rows()) < 9:
                assert time.monotonic() < deadline, rows
                time.sleep(0.1)
        refused = {r["data"]["ticket"]["bot"]: r["data"]["ticket"] for r in rows
                   if r["type"] == "heavy_slot_refused"}
        assert {b: t["place"] for b, t in refused.items()} == {"beta": 1, "gamma": 2}
        takes = [r["data"] for r in rows if r["type"] == "heavy_slot_acquired"]
        assert len(takes) == 3
        assert [t["ticket"]["n"] for t in takes if "ticket" in t] == [refused["beta"]["n"]]
        (dropped,) = [r["data"] for r in rows if r["type"] == "heavy_slot_ticket_dropped"]
        assert (dropped["ticket"]["n"], dropped["ticket"]["idle_s"]) == (refused["gamma"]["n"], 180)

    # A run as a caller sees it that ends, right after the wrapper, every process
    # the run left. The plane's door is a stand-in: shell text that takes the place
    # of emit_fleet_event in a lib-common beside a copy of the wrapper.
    DOOR = 'sleep 0.5; echo "$1" >> "$STUB_DIR/door"'
    STARTED = ('for _ in $(seq 200); do grep -qs acquired "$STUB_DIR/door" && break; '
               'sleep 0.05; done\n')  # the job goes on once its start row is in

    @staticmethod
    def _run_and_end_leftovers(se, door: str, job: str, wait_s: int = 20) -> tuple:
        """The exit status, how long the wrapper stayed after the release, and the
        rows that reached the door."""
        rt, reached = se.tmp / "rt", se.tmp / "door"
        rt.mkdir()
        bound, text = "\nEMIT_WAIT_S = 20 ", WRAPPER.read_text()
        assert text.count(bound) == 1
        (rt / "heavy-slot.py").write_text(text.replace(bound, f"\nEMIT_WAIT_S = {wait_s} "))
        (rt / "heavy-slot.py").chmod(0o755)
        (rt / "lib-common.sh").write_text(f"emit_fleet_event() {{ {door}; }}\n")
        _stub(se, job)
        env = {k: v for k, v in se.env.items()
               if k not in ("HEAVY_SLOT_EVENTS_FILE", "PLANE_EMIT_DISABLED")}
        p = subprocess.Popen([str(rt / "heavy-slot.py"), "run", "--", "pytest"], env=env,
                             start_new_session=True, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        try:
            status = p.wait(timeout=60)
            ended = time.time()
        finally:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:  # nothing was left
                pass
        rows = reached.read_text().split() if reached.exists() else []
        return status, ended - _record(se)["released_epoch"], rows

    def test_a_run_sends_its_end_row_before_its_caller_ends_the_leftovers(self, se):
        """The start row shows the door works; on a detached send it comes alone."""
        status, _, rows = self._run_and_end_leftovers(se, self.DOOR, self.STARTED + "exit 7")
        assert (status, rows) == (7, ["heavy_slot_acquired", "heavy_slot_released"])

    def test_a_stopped_run_sends_both_rows_before_its_caller_ends_the_leftovers(self, se):
        _arm(se)
        low = ('printf "MemTotal: 16384000 kB\\nMemAvailable: 1024000 kB\\n" '
               '> "$HEAVY_SLOT_PROC/meminfo"\nexec sleep 60\n')
        status, _, rows = self._run_and_end_leftovers(se, self.DOOR, self.STARTED + low)
        assert (status, rows) == (79, ["heavy_slot_acquired", "heavy_slot_stopped",
                                       "heavy_slot_released"])

    @pytest.mark.parametrize("door, job, status, least", [
        ("exit 9", "exit 7", 7, 0),
        ("sleep 600", "exit 7", 7, 1),
        ("sleep 600", "kill -TERM $$", -signal.SIGTERM, 1),
    ], ids=["fails", "hangs", "hangs-after-a-signal"])
    def test_the_jobs_exit_status_outlives_a_door_that_fails_or_hangs(self, se, door, job,
                                                                      status, least):
        """A hung door is waited for, up to the bound (a second here), and no longer."""
        got, stayed, rows = self._run_and_end_leftovers(se, door, job, wait_s=1)
        assert (got, rows) == (status, []) and least <= stayed < 30, stayed


# --- the stop line (#2221) ----------------------------------------------------------


def _arm(se, text=None, **lines) -> None:
    """Write state/heavy-slot/run-lines: the given text, or fast lines for a test."""
    se.state.mkdir(parents=True, exist_ok=True)
    if text is None:
        lines = {"stop_mib": 3800, "debounce_reads": 2, "poll_s": 0.1, "grace_s": 5, **lines}
        text = "".join(f"{k} = {v}\n" for k, v in lines.items())
    (se.state / "run-lines").write_text(text)


def _mem(se, mib: int) -> None:
    proc = se.tmp / "proc"
    proc.mkdir(exist_ok=True)
    tmp = proc / ".meminfo"
    tmp.write_text(f"MemTotal:       16384000 kB\nMemAvailable:   {mib * 1024} kB\n")
    os.replace(tmp, proc / "meminfo")
    (proc / "loadavg").write_text("1.00 1.00 1.00 1/100 42\n")


def _stub(se, text: str) -> None:
    stub = se.tmp / "bin" / "pytest"
    stub.write_text("#!/bin/bash\n" + text)
    stub.chmod(0o755)


def _gone(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                         text=True).stdout.strip()
    return out == "" or out.startswith("Z")


def _pid_of(path: Path) -> int:
    return int(_wait_for(lambda: path.exists() and path.read_text().strip() or None))


class TestTheStopLine:
    def test_with_no_run_lines_the_default_line_watches_the_run(self, se):
        _stub(se, 'ps -o pgid= -p $$ | tr -d " " > "$STUB_DIR/pg.self"\n'
                  'echo $$ > "$STUB_DIR/pid.self"\n'
                  'touch "$STUB_DIR/ran.$$"\n')
        assert _run(se, "pytest").returncode == 0
        assert (se.tmp / "pg.self").read_text().strip() == (se.tmp / "pid.self").read_text().strip()
        rec = _record(se)
        assert rec["lines"]["stop_mib"] == 3800 and rec["lines_from"] == "default"
        released = [e for e in _events(se) if e["type"] == "heavy_slot_released"][0]
        assert set(released["data"]) == {"slot", "shape", "exit", "started_at", "duration_s",
                                         "waited_s", "peak"}

    def test_every_release_says_what_its_run_drew(self, se):
        """MemAvailable at the start and at its lowest, and the job's largest PSS,
        read on every plain run (#1645)."""
        assert _run(se, "pytest", STUB_SLEEP=0.3).returncode == 0
        (row,) = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_released"]
        peak = row["peak"]
        assert (peak["mem_available_mib_start"], peak["mem_available_mib_low"]) == (65536, 65536)
        assert peak["readings"] >= 1 and peak["unreadable"] == 0
        assert isinstance(peak.get("job_pss_mib_high"), int) == LINUX
        assert row["waited_s"] == 0 and _record(se)["peak"] == peak

    def test_an_armed_run_leads_a_session_of_its_own(self, se):
        _arm(se)
        _mem(se, 8000)
        _stub(se, 'ps -o pgid= -p $$ | tr -d " " > "$STUB_DIR/pg.self"\n'
                  'echo $$ > "$STUB_DIR/pid.self"\n'
                  'ps -o pgid= -p $PPID | tr -d " " > "$STUB_DIR/pg.parent"\n'
                  'touch "$STUB_DIR/ran.$$"\n')
        assert _run(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc").returncode == 0
        own = (se.tmp / "pid.self").read_text().strip()
        assert (se.tmp / "pg.self").read_text().strip() == own
        assert (se.tmp / "pg.parent").read_text().strip() != own

    @pytest.mark.parametrize("text", [
        "bogus = 1\n",
        "stop_mib = lots\n",
        "stop_mib = 0\n",
        "stop_mib = 3800\ndebounce_reads = 0\n",
        "stop_mib = 3800\ndebounce_reads = 1.5\n",
        "stop_mib = 3800\npoll_s = 61\n",
        None,  # a directory named run-lines
    ])
    def test_a_run_lines_file_it_cannot_read_refuses_before_the_slot(self, se, text):
        if text is None:
            (se.state / "run-lines").mkdir(parents=True)
        else:
            _arm(se, text)
        r = _run(se, "pytest")
        assert r.returncode == EX_REFUSED
        assert "NOT RUN" in r.stderr and "2221" in r.stderr
        assert _ran(se.tmp) == []
        assert not (se.state / "slot-0.lock").exists()
        (refused,) = [e for e in _events(se) if e["type"] == "heavy_slot_refused"]
        assert refused["data"]["where"] == "lines"

    def test_a_render_start_line_it_cannot_read_refuses_the_render(self, hs, tmp_path,
                                                                  monkeypatch, capsys):
        # #3280: a render whose start line (MemAvailable and the load) cannot be read is
        # refused before the slot, at EX_REFUSED. The scope check is stubbed, so the start
        # line is reached on any host.
        (tmp_path / "state").mkdir()
        monkeypatch.setenv("HEAVY_SLOT_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("HEAVY_SLOT_PROC", str(tmp_path / "no-proc"))
        monkeypatch.setattr(hs, "_scope_unavailable", lambda: None)
        assert hs._render_admission("chromium") == EX_REFUSED
        err = capsys.readouterr().err
        assert err.startswith("heavy-slot: NOT RUN: the render start line cannot be read: "), err

    def test_free_memory_under_the_line_stops_the_run_after_the_debounce(self, se):
        _arm(se)
        _mem(se, 8000)
        p = _start(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc", STUB_WAIT=se.tmp / "never")
        _wait_for(lambda: _ran(se.tmp))
        time.sleep(0.4)
        assert p.poll() is None
        _mem(se, 3000)
        assert p.wait(30) == 79
        assert (se.tmp / "term").exists()
        rec = _record(se)
        assert rec["state"] == "released" and rec["exit"] == 79 and rec["ended"] == "stopped"
        assert rec["stop"]["line"] == "stop_mib" and "3000" in rec["stop"]["reading"]
        events = _events(se)
        assert [e["type"] for e in events] == [
            "heavy_slot_acquired", "heavy_slot_stopped", "heavy_slot_released"]
        assert events[2]["data"]["stop"]["line"] == "stop_mib"
        # a stopped run's row keeps every field and value it had before #1645, and
        # gains the run's wait and the job's PSS, as every row does
        row = events[2]["data"]
        assert set(row) == {"slot", "shape", "exit", "started_at", "duration_s", "ended", "stop",
                            "peak", "waited_s"}
        assert (row["exit"], row["ended"], row["stop"], row["waited_s"]) == (
            79, "stopped", rec["stop"], 0)
        assert row["peak"] == rec["peak"] == events[1]["data"]["peak"]
        peak = dict(row["peak"])
        assert isinstance(peak.pop("job_pss_mib_high", None), int) == LINUX
        assert set(peak) == {"mem_available_mib_start", "mem_available_mib_low", "readings",
                             "unreadable"}
        assert (peak["mem_available_mib_start"], peak["mem_available_mib_low"]) == (8000, 3000)
        (se.state / "run-lines").unlink()
        assert _run(se, "pytest").returncode == 0  # the slot is free

    def test_an_armed_run_that_stays_over_the_line_ends_as_before(self, se):
        _arm(se)
        _mem(se, 8000)
        r = _run(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc", STUB_RC=3, STUB_SLEEP=0.5)
        assert r.returncode == 3
        events = _events(se)
        assert "heavy_slot_stopped" not in [e["type"] for e in events]
        released = [e for e in events if e["type"] == "heavy_slot_released"][0]
        assert set(released["data"]) == {"slot", "shape", "exit", "started_at", "duration_s",
                                         "waited_s", "peak"}
        assert released["data"]["peak"]["mem_available_mib_low"] == 8000
        assert _record(se)["ended"] == "done"

    def test_a_reading_that_fails_never_stops_the_run(self, se):
        _arm(se)
        (se.tmp / "proc" / "meminfo").unlink()  # no meminfo here
        bad = se.tmp / "bad-vm-stat"
        bad.write_text("#!/bin/sh\nexit 1\n")
        bad.chmod(0o755)
        r = _run(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc", HEAVY_SLOT_VM_STAT=bad,
                 STUB_RC=5, STUB_SLEEP=0.6)
        assert r.returncode == 5
        peak = _record(se)["peak"]
        assert peak["unreadable"] >= 1
        assert "heavy_slot_stopped" not in [e["type"] for e in _events(se)]
        # no reading of free memory succeeded: its figures are left out, never 0 (#1645)
        assert "mem_available_mib_start" not in peak and "mem_available_mib_low" not in peak
        (row,) = [e["data"] for e in _events(se) if e["type"] == "heavy_slot_released"]
        assert row["peak"] == peak

    def test_the_stop_reaches_a_process_that_left_the_group(self, se):
        _arm(se)
        _mem(se, 8000)
        _stub(se, 'trap \'touch "$STUB_DIR/term"; exit 143\' TERM\n'
                  'python3 -c \'import os, sys, time\n'
                  'os.setsid()\n'
                  'open(sys.argv[1], "w").write(str(os.getpid()))\n'
                  'time.sleep(60)\' "$STUB_DIR/esc.pid" &\n'
                  'touch "$STUB_DIR/ran.$$"\n'
                  'while [ ! -e "$STUB_DIR/never" ]; do sleep 0.05; done\n')
        p = _start(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc")
        esc = _pid_of(se.tmp / "esc.pid")
        time.sleep(0.5)  # a few readings walk it
        _mem(se, 3000)
        assert p.wait(30) == 79
        _wait_for(lambda: _gone(esc))
        (stopped,) = [e for e in _events(se) if e["type"] == "heavy_slot_stopped"]
        assert stopped["data"]["escapees"] == 1 and stopped["data"]["still_running"] == []

    def test_what_ignores_term_is_killed_after_the_grace(self, se):
        _arm(se, grace_s=0.5)
        _mem(se, 8000)
        _stub(se, 'trap "" TERM\n'
                  'bash -c \'trap "" TERM; echo $$ > "$STUB_DIR/ign.pid"; sleep 60\' &\n'
                  'touch "$STUB_DIR/ran.$$"\n'
                  'while [ ! -e "$STUB_DIR/never" ]; do sleep 0.05; done\n')
        p = _start(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc")
        ign = _pid_of(se.tmp / "ign.pid")
        _mem(se, 3000)
        assert p.wait(30) == 79
        _wait_for(lambda: _gone(ign))
        (stopped,) = [e for e in _events(se) if e["type"] == "heavy_slot_stopped"]
        assert stopped["data"]["sigkill"] is True

    def test_a_signal_to_an_armed_wrapper_reaches_its_whole_group(self, se):
        _arm(se)
        _mem(se, 8000)
        _stub(se, 'trap \'touch "$STUB_DIR/term"; exit 143\' TERM\n'
                  'sleep 60 &\n'
                  'echo $! > "$STUB_DIR/bg.pid"\n'
                  'touch "$STUB_DIR/ran.$$"\n'
                  'while [ ! -e "$STUB_DIR/never" ]; do sleep 0.05; done\n')
        p = _start(se, "pytest", HEAVY_SLOT_PROC=se.tmp / "proc")
        bg = _pid_of(se.tmp / "bg.pid")
        _wait_for(lambda: _ran(se.tmp))
        p.send_signal(signal.SIGTERM)
        assert p.wait(30) in (143, -signal.SIGTERM)
        _wait_for(lambda: _gone(bg))
        assert (se.tmp / "term").exists()
        assert _record(se)["state"] == "released"
        assert "heavy_slot_stopped" not in [e["type"] for e in _events(se)]

    def test_status_always_shows_the_run_line(self, se):
        out = _status(se).stdout
        assert "run line:" in out and "3800" in out and "(default)" in out
        info = json.loads(_status(se, "--json").stdout)["run_lines"]
        assert info["stop_mib"] == 3800 and info["file"] == "default"
        _arm(se, "poll_s = 1\n")  # a file sets values over the defaults
        info = json.loads(_status(se, "--json").stdout)["run_lines"]
        assert info["stop_mib"] == 3800 and info["poll_s"] == 1
        _arm(se, "bogus = 1\n")
        assert "NOT ARMED" in _status(se).stdout
        assert "error" in json.loads(_status(se, "--json").stdout)["run_lines"]


# --- the time limit (#2043) --------------------------------------------------------


class TestTheTimeLimit:
    """A plain run still running max_minutes after its own start is stopped."""

    def test_a_run_over_its_limit_is_stopped_and_says_why(self, se):
        _arm(se, max_minutes=0.02)
        r = _run(se, "pytest", STUB_WAIT=se.tmp / "never")
        assert r.returncode == 79, r.stderr
        assert (se.tmp / "term").exists()
        reading = "still running after 0.02 min"
        rec = _record(se)
        assert (rec["state"], rec["exit"], rec["ended"], rec["stop"]) == (
            "released", 79, "stopped", {"line": "max_minutes", "reading": reading})
        assert rec["duration_s"] >= 1.2
        events = _events(se)
        assert [e["type"] for e in events] == [
            "heavy_slot_acquired", "heavy_slot_stopped", "heavy_slot_released"]
        assert (events[1]["data"]["line"], events[1]["data"]["reading"]) == ("max_minutes", reading)
        assert events[2]["data"]["stop"] == rec["stop"]
        said = r.stderr.splitlines()[-1]
        assert said.startswith("heavy-slot: run STOPPED after "), said
        assert f"(max_minutes): {reading}. SIGTERM went to its process group" in said, said
        assert said.endswith("Something in it may hang: find it before you start this again. "
                             "Exit 79 (#2221)."), said
        _arm(se)
        assert _run(se, "pytest").returncode == 0  # the slot is free

    def test_the_wait_in_the_queue_does_not_count(self, se):
        p = _hold(se)
        assert _run(se, "pytest", BOT_ID="beta").returncode == 75
        _age(se, 100, bots=("beta",))  # it asked 100 s ago
        assert _release(se, p) == 0
        _arm(se, max_minutes=0.5)
        r = _run(se, "pytest", BOT_ID="beta", STUB_SLEEP=0.5)
        assert r.returncode == 0, r.stderr
        assert _record(se)["waited_s"] >= 100 and _record(se)["ended"] == "done"

    def test_the_limit_holds_where_free_memory_cannot_be_read(self, se):
        _arm(se, max_minutes=0.01)
        (se.tmp / "proc" / "meminfo").unlink()
        bad = se.tmp / "bad-vm-stat"
        bad.write_text("#!/bin/sh\nexit 1\n")
        bad.chmod(0o755)
        r = _run(se, "pytest", HEAVY_SLOT_VM_STAT=bad, STUB_WAIT=se.tmp / "never")
        assert r.returncode == 79, r.stderr
        rec = _record(se)
        assert rec["stop"]["line"] == "max_minutes" and rec["peak"]["readings"] == 0

    def test_the_off_line_turns_the_limit_off_too(self, se):
        _arm(se, "stop = off\nmax_minutes = 0.001\npoll_s = 0.1\n")
        r = _run(se, "pytest", STUB_RC=3, STUB_SLEEP=0.6)
        assert r.returncode == 3, r.stderr
        assert "and so is the time limit" in r.stderr
        assert _record(se)["ended"] == "done"
        assert "or the run hangs" in _status(se).stdout
        # the control: the same limit and job without the off line
        _arm(se, "max_minutes = 0.001\npoll_s = 0.1\n")
        assert _run(se, "pytest", STUB_RC=3, STUB_SLEEP=5).returncode == 79

    @pytest.mark.parametrize("value", [
        "0", "-1", "nan", "inf", "off", "two hours", "1440.5", "9000"])
    def test_a_value_that_is_no_limit_is_refused(self, hs, tmp_path, value):
        why = _refusal(hs, tmp_path, f"max_minutes = {value}\n")
        assert why.endswith("max_minutes needs a positive number of at most 1440"), why

    def test_a_tiny_limit_and_a_whole_day_are_taken(self, hs, tmp_path):
        for value in (0.001, 1440):
            (tmp_path / "run-lines").write_text(f"max_minutes = {value}\n")
            assert hs.run_lines(tmp_path)[0]["max_minutes"] == value
        # a render's own limit is not bound by the day
        (tmp_path / "render-lines").write_text("max_minutes = 9000\n")
        assert hs.render_lines(tmp_path)[0]["max_minutes"] == 9000

    @staticmethod
    def _told(hs, second: int, **record) -> tuple:
        """What a refusal and `status` say of a run started at 14:03 and `second`, 47
        minutes later."""
        start = time.mktime((2026, 1, 5, 14, 3, second, 0, 0, -1))
        rec = {"state": "held", "fleet": "testfleet", "bot": "alpha", "tool": "pytest",
               "shape": "pytest -q", "pid": 7, "started_epoch": int(start), **record}
        now = start + 47 * 60
        return hs._holding(rec, now), hs._status_line(0, True, rec, "this-boot", now)

    @pytest.mark.parametrize("second, limit, end", [
        (0, 150, "16:34"),  # 16:33:00, and up to 21 s to end it: said to the full minute
        (39, 150, "16:34"),
        (40, 150, "16:35"),
        (0, 1440, "14:04"),
    ])
    def test_those_who_wait_read_when_it_is_stopped_at_the_latest(self, hs, second, limit, end):
        refusal, status = self._told(hs, second, lines={**hs.RUN_LINES, "max_minutes": limit})
        assert refusal == ("testfleet/alpha running pytest since 14:03 (47 min), "
                           f"stopped at {end} at the latest")
        assert status == ("slot 0: HELD by testfleet/alpha since 14:03 (47 min, pid 7), "
                          f"stopped at {end} at the latest — pytest -q")

    @pytest.mark.parametrize("kind", ["older", "off", "no lines", "render", "odd", "text"])
    def test_a_run_without_a_limit_has_no_end_time(self, hs, kind):
        lines = dict(hs.RUN_LINES)
        record = {"lines": lines}
        if kind == "older":  # started by a version that knew no limit for a plain run
            del lines["max_minutes"]
        elif kind == "off":
            lines["stop"] = "off"
        elif kind == "no lines":
            record = {}
        elif kind == "render":  # it keeps its words
            record = {"lines": dict(hs.RENDER_LINES), "profile": "render", "unit": "a-scope"}
        else:
            lines["max_minutes"] = 1e300 if kind == "odd" else "soon"
        refusal, status = self._told(hs, 0, **record)
        assert refusal == "testfleet/alpha running pytest since 14:03 (47 min)"
        assert status == ("slot 0: HELD by testfleet/alpha since 14:03 (47 min, pid 7) — pytest -q"
                          + (" (render, scope a-scope)" if kind == "render" else ""))

    def test_a_refusal_and_status_name_the_end_of_the_run_under_way(self, se):
        p = _hold(se)
        r = _run(se, "pytest", BOT_ID="beta")
        assert r.returncode == 75
        end = re.search(r" min\), stopped at (\d\d:\d\d) at the latest\. Heavy jobs run", r.stderr)
        assert end, r.stderr
        out = _status(se).stdout
        assert f"), stopped at {end[1]} at the latest — pytest -q" in out, out
        assert "or once it has run 150 min" in out, out
        assert _release(se, p) == 0
        assert "at the latest" not in _status(se).stdout


# --- the host's bounds and its one off (#2790) -----------------------------------


def _refusal(hs, d: Path, text: str) -> str:
    """What run_lines refuses a run-lines file holding text with."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "run-lines").write_text(text)
    with pytest.raises(hs.LinesError) as refused:
        hs.run_lines(d)
    return str(refused.value)


class TestTheHostsBounds:
    def test_the_fallback_is_this_hosts_numbers_inside_its_own_bounds(self, hs):
        assert hs.RUN_LINES == {
            "stop_mib": 3800, "debounce_reads": 2, "poll_s": 2, "grace_s": 10,
            "max_minutes": 150, "stop_mib_floor": 3000, "notice_within_s": 6,
            "stopped_within_s": 21, "stop": "on"}
        render = hs.RENDER_LINES
        assert (render["stop_mib"], render["poll_s"], render["stop_mib_floor"],
                render["notice_within_s"]) == (3800, 2, 3000, 6)
        assert "stopped_within_s" not in render and "stop" not in render  # no grace, no off
        assert hs._bounds_broken(dict(hs.RUN_LINES)) is None
        assert hs._bounds_broken(dict(render)) is None

    def test_each_bound_holds_at_its_edge(self, hs):
        run, render = dict(hs.RUN_LINES), dict(hs.RENDER_LINES)
        assert hs._bounds_broken({**run, "stop_mib": 3000}) is None  # at the floor
        assert "stop_mib_floor" in hs._bounds_broken({**run, "stop_mib": 2999.9})
        assert hs._bounds_broken({**run, "debounce_reads": 3}) is None  # noticed in 6 s
        assert "notice_within_s" in hs._bounds_broken({**run, "debounce_reads": 4})
        assert hs._bounds_broken({**run, "grace_s": 17}) is None  # stopped in 4 + 17 s
        assert "stopped_within_s" in hs._bounds_broken({**run, "grace_s": 17.5})
        # 30 x 0.2 s is 6.000000000000001 in floats: still 6 s
        assert hs._bounds_broken({**run, "debounce_reads": 30, "poll_s": 0.2, "grace_s": 15}) is None
        assert hs._bounds_broken({**render, "poll_s": 6}) is None  # one reading is a render's notice
        assert "notice_within_s" in hs._bounds_broken({**render, "poll_s": 6.5})
        assert "stop_mib_floor" in hs._bounds_broken({**render, "stop_mib": 2999})

    @pytest.mark.parametrize("text, bound", [
        ("stop_mib = 2999\n", "stop_mib_floor"),  # under this host's floor
        ("stop_mib_floor = 3500\nstop_mib = 3400\n", "stop_mib_floor"),  # under the file's own
        ("stop_mib_floor = 3900\n", "stop_mib_floor"),  # a floor over this host's line
        ("debounce_reads = 4\n", "notice_within_s"),  # 4 readings 2 s apart: 8 s
        ("poll_s = 3.5\n", "notice_within_s"),  # 2 readings 3.5 s apart: 7 s
        ("notice_within_s = 3\n", "notice_within_s"),  # this host's 4 s notice
        ("grace_s = 17.5\n", "stopped_within_s"),  # 4 s + 17.5 s
        ("stopped_within_s = 12\n", "stopped_within_s"),  # 4 s + 10 s
        ("stop = off\nstop_mib = 100\n", "stop_mib_floor"),  # the off line excuses no number
    ])
    def test_a_run_lines_file_outside_its_bounds_is_refused(self, hs, tmp_path, text, bound):
        why = _refusal(hs, tmp_path, text)
        assert "breaks its bounds" in why and bound in why and "#2790" in why, why

    @pytest.mark.parametrize("text", [
        "stop = on\n", "stop = OFF\n", "stop = no\n", "stop = 0\n", "stop = false\n",
        "stop =\n", "stop_mib = off\n", "stop_mib = 0\n", "stop_mib = -1\n",
        "stop_mib = inf\n", "stop_mib = nan\n", "stop_mib_floor = 0\n",
        "debounce_reads = inf\n", "grace_s = nan\n", "notice_within_s = inf\n",
        "stopped_within_s = 0\n",
    ])
    def test_a_value_that_acts_as_an_off_stays_refused(self, hs, tmp_path, text):
        _refusal(hs, tmp_path, text)

    @pytest.mark.parametrize("text, said", [
        ("stop_mib = 2999\n", "stop_mib_floor"),
        ("stop = on\n", "stop takes one value, off"),
    ])
    def test_a_refused_file_refuses_every_run_before_the_slot(self, se, text, said):
        _arm(se, text)
        r = _run(se, "pytest")
        assert r.returncode == EX_REFUSED, r.stderr
        assert "NOT RUN" in r.stderr and said in r.stderr, r.stderr
        assert _ran(se.tmp) == [] and not (se.state / "slot-0.lock").exists()
        (refused,) = [e for e in _events(se) if e["type"] == "heavy_slot_refused"]
        assert refused["data"]["where"] == "lines" and said in refused["data"]["why"]
        assert "NOT ARMED" in _status(se).stdout

    def test_a_file_sets_the_hosts_own_bounds(self, se):
        _arm(se, "stop_mib_floor = 2000\nstop_mib = 2500\nnotice_within_s = 10\n"
                 "stopped_within_s = 30\ndebounce_reads = 4\npoll_s = 0.1\ngrace_s = 20\n")
        assert _run(se, "pytest").returncode == 0
        lines = _record(se)["lines"]
        assert (lines["stop_mib"], lines["stop_mib_floor"], lines["notice_within_s"],
                lines["stopped_within_s"], lines["stop"]) == (2500, 2000, 10, 30, "on")

    def test_the_off_line_is_the_one_off_and_says_so_on_every_run(self, se):
        # fast lines: with the stop on, this host would stop the job in a fraction of a second
        _arm(se, "# the host's one off\nstop = off\npoll_s = 0.1\n")
        _mem(se, 3000)
        r = _run(se, "pytest", STUB_RC=3, STUB_SLEEP=0.6)
        assert r.returncode == 3, r.stderr
        assert "memory stop is OFF" in r.stderr and "stop = off" in r.stderr and "#2790" in r.stderr
        rec = _record(se)
        assert rec["lines"]["stop"] == "off" and rec["ended"] == "done"
        # read all the same, under the line every time, and never stopped (#1645)
        assert rec["peak"]["mem_available_mib_low"] == 3000 and rec["peak"]["readings"] >= 2
        events = _events(se)
        assert [e["type"] for e in events] == ["heavy_slot_acquired", "heavy_slot_released"]
        assert events[0]["data"]["stop"] == "off" and events[1]["data"]["peak"] == rec["peak"]
        # the control: the same lines and job with the stop on are stopped
        _arm(se, "poll_s = 0.1\n")
        r = _run(se, "pytest", STUB_RC=3, STUB_SLEEP=5)
        assert r.returncode == 79, r.stderr
        assert "memory stop is OFF" not in r.stderr
        assert "may hang" not in r.stderr  # said of a time limit only
        acquired = [e for e in _events(se) if e["type"] == "heavy_slot_acquired"]
        assert len(acquired) == 2 and "stop" not in acquired[1]["data"]

    def test_a_signal_still_reaches_the_whole_group_with_the_stop_off(self, se):
        _arm(se, "stop = off\n")
        _stub(se, 'trap \'touch "$STUB_DIR/term"; exit 143\' TERM\n'
                  'sleep 60 &\n'
                  'echo $! > "$STUB_DIR/bg.pid"\n'
                  'touch "$STUB_DIR/ran.$$"\n'
                  'while [ ! -e "$STUB_DIR/never" ]; do sleep 0.05; done\n')
        p = _start(se, "pytest")
        bg = _pid_of(se.tmp / "bg.pid")
        _wait_for(lambda: _ran(se.tmp))
        p.send_signal(signal.SIGTERM)
        assert p.wait(30) in (143, -signal.SIGTERM)
        _wait_for(lambda: _gone(bg))
        assert (se.tmp / "term").exists()
        assert _record(se)["state"] == "released"

    def test_status_shows_the_bounds_and_the_off_line(self, se):
        out = _status(se).stdout
        assert "floor 3000 MiB, notice within 6 s, stopped within 21 s (default)" in out, out
        info = json.loads(_status(se, "--json").stdout)["run_lines"]
        assert (info["stop"], info["stop_mib_floor"], info["notice_within_s"],
                info["stopped_within_s"]) == ("on", 3000, 6, 21)
        _arm(se, "stop = off\n")
        assert "run line: OFF" in _status(se).stdout
        assert json.loads(_status(se, "--json").stdout)["run_lines"]["stop"] == "off"
