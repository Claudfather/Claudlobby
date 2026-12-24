"""The heavy slot's render profile: `heavy-slot.py run --profile render -- ARGV`.

A headless browser render starts only inside the host's render start line, with
the heavy slot taken through its queue; it runs in a systemd user scope of its
own with the session bus cut; and its runner kills the whole scope when a
reading crosses a stop line, or when the runner itself dies. After a kill no render starts for 30
minutes, and two kills in one local day hold renders until the fleet's manager
or the operator lifts the hold. Each test drives
the real wrapper with injected readings: HEAVY_SLOT_PROC is a directory
standing in for /proc's meminfo and loadavg, and a job moves a reading across a
line by rewriting that directory, so nothing here loads the host. The retry
rule's tests date their kills by writing the render record the runner reads.
Tests that start a scope need a systemd user manager and skip without one; the
refusals made before any scope exists run on every Linux host.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import select
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import constructed_env, load_lib_module

REPO = Path(__file__).resolve().parent.parent
WRAPPER = REPO / "claudlobby/_runtime_scripts" / "heavy-slot.py"
LINUX = sys.platform.startswith("linux")
EX_TEMPFAIL = 75
EX_STOPPED = 79
EX_REFUSED = 80  # the wrapper refused the run and started nothing (#3280)

needs_linux = pytest.mark.skipif(not LINUX, reason="a render runs in a systemd user scope: Linux only")
browser_needs_linux = pytest.mark.skipif(not LINUX, reason="a plain run starts a browser on Linux only")

# `cross MEM_MIB LOAD1 LOAD5`: what a job runs to move the injected readings
# across a line. Each file is replaced whole, so a reading is never half written.
CROSS = """#!/bin/sh
printf 'MemTotal:       16384000 kB\\nMemAvailable:   %s kB\\n' "$(($1 * 1024))" > "$HEAVY_SLOT_PROC/.meminfo"
mv "$HEAVY_SLOT_PROC/.meminfo" "$HEAVY_SLOT_PROC/meminfo"
printf '%s %s 1.00 2/700 4242\\n' "$2" "$3" > "$HEAVY_SLOT_PROC/.loadavg"
mv "$HEAVY_SLOT_PROC/.loadavg" "$HEAVY_SLOT_PROC/loadavg"
"""


def _readings(proc: Path, mem_mib: int, load1: float = 2.0, load5: float = 2.0) -> None:
    for name, text in (
        ("meminfo", f"MemTotal:       16384000 kB\nMemFree:          512000 kB\n"
                    f"MemAvailable:   {mem_mib * 1024} kB\n"),
        ("loadavg", f"{load1:.2f} {load5:.2f} 1.00 2/700 4242\n"),
    ):
        tmp = proc / f".{name}"
        tmp.write_text(text)
        os.replace(tmp, proc / name)


@pytest.fixture(scope="module")
def user_scope():
    """A systemd user manager that can make a scope here, or a skip naming why not."""
    if not LINUX:
        pytest.skip("a render scope is a systemd user scope: Linux only")
    if shutil.which("systemd-run") is None:
        pytest.skip("no systemd-run on this host")
    probe = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"],
                           capture_output=True, text=True, timeout=60)
    if probe.returncode != 0:
        pytest.skip(f"no systemd user manager to make a scope: {probe.stderr.strip()[:200]}")


@pytest.fixture(scope="session")
def stub_chromium(tmp_path_factory) -> str:
    """What the stub browsers run under. The runner tells a browser by its executable
    (/proc/PID/exe), so on Linux this is a copy of the system's python3 named chromium;
    elsewhere python3 itself."""
    if not LINUX:
        return "python3"
    src = Path("/usr/bin/python3") if Path("/usr/bin/python3").exists() else Path(shutil.which("python3"))
    path = tmp_path_factory.mktemp("stub-browser") / "chromium"
    shutil.copy2(src.resolve(), path)
    return str(path)


@pytest.fixture()
def rs(tmp_path, stub_chromium):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "cross").write_text(CROSS)
    (bin_dir / "cross").chmod(0o755)
    proc = tmp_path / "proc"
    proc.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    # Fast polls and a short limit for a test; every line is the shipped default.
    (state / "render-lines").write_text("# a test's polls\npoll_s = 0.1\nmax_minutes = 2\n")
    env = constructed_env(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        HEAVY_SLOT_DIR=state,
        HEAVY_SLOT_EVENTS_FILE=tmp_path / "events.jsonl",
        HEAVY_SLOT_PROC=proc,
        HEAVY_SLOT_BOOT_ID="this-boot",
        FLEET_NAME="testfleet",
        BOT_ID="alpha",
        STUB_DIR=tmp_path,
        STUB_CHROMIUM=stub_chromium,
        PLANE_EMIT_DISABLED="1",
        HEAVY_SLOT_POLICY_ROOT=tmp_path / "policy-root",
        TZ="UTC",
    )
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):  # the user's own manager makes the scope
        if key in os.environ:
            env[key] = os.environ[key]
    _readings(proc, 6000)
    ns = SimpleNamespace(env=env, tmp=tmp_path, state=state, proc=proc, events=tmp_path / "events.jsonl")
    yield ns
    # A test that failed part way may leave its scope: end it, as the runner would.
    try:
        cgroup = json.loads((state / "slot-0.lock").read_text()).get("cgroup") or ""
    except (OSError, ValueError):
        cgroup = ""
    if cgroup.endswith(".scope") and "/heavy-render-" in cgroup:
        try:
            Path(f"/sys/fs/cgroup{cgroup}/cgroup.kill").write_text("1")
        except OSError:
            pass


def _render(rs, *argv, timeout: float = 60, **extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(WRAPPER), "run", "--profile", "render", "--", *argv],
        env={**rs.env, **{k: str(v) for k, v in extra.items()}},
        capture_output=True, text=True, timeout=timeout,
    )


def _events(rs) -> list:
    if not rs.events.exists():
        return []
    return [json.loads(line) for line in rs.events.read_text().splitlines() if line.strip()]


def _of(rs, kind: str) -> list:
    return [e["data"] for e in _events(rs) if e["type"] == kind]


def _record(rs) -> dict:
    """The slot's record, read as the module's own _read reads it (#2125, #2866): an
    empty or half-written file is no record yet. _acquire creates the file empty
    before its first record is written, so a poll can land between."""
    try:
        rec = json.loads((rs.state / "slot-0.lock").read_text() or "{}")
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) else {}


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _alive(pid: int, word: str = "sleep") -> bool:
    """A live process with this pid that still runs `word` (never a zombie)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return stat[stat.rindex(b")") + 2:][:1] not in (b"Z", b"X") and word.encode() in cmd


def _wait_for(pred, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


def _kill(epoch: float, line: str = "stop_mib", by: str = "runner") -> dict:
    """A kill as the render record holds one."""
    return {"kind": "kill", "epoch": epoch, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)),
            "unit": f"heavy-render-testfleet-alpha-{int(epoch)}-1", "line": line, "by": by}


def _write_render_record(rs, *entries: dict) -> None:
    (rs.state / "render-record").write_text("".join(json.dumps(e) + "\n" for e in entries))


def _render_record(rs) -> list:
    path = rs.state / "render-record"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _noon(days_ago: int) -> float:
    """Noon UTC that many days ago: the fixture's TZ is UTC, so it is that local day."""
    return float((int(time.time()) // 86400 - days_ago) * 86400 + 12 * 3600)


def _lift(rs, *args: str, env: dict = None) -> subprocess.CompletedProcess:
    return subprocess.run([str(WRAPPER), "lift-hold", *args], env=env or rs.env,
                          capture_output=True, text=True, timeout=60)


def _refused_at(rs) -> list:
    return [d["where"] for d in _of(rs, "heavy_slot_refused")]


# --- the tests' own reader of the slot's record -----------------------------------

def test_a_poll_between_the_lock_and_its_record_reads_no_record_yet(rs):
    """_acquire creates the lock file empty before its first record is written, so
    a poll can read it in between (#2125, #2866). CI hit an empty record in the
    scope test's poll (run 42850852913: JSONDecodeError). The tests read it as the
    module's own _read does, as no record yet, and poll on."""
    lock = rs.state / "slot-0.lock"
    lock.write_text("")  # created by _acquire, not yet written
    assert _record(rs) == {}
    lock.write_text('{"state": "rel')  # caught mid-write
    assert _record(rs) == {}
    lock.write_text("")
    reads = []

    def poll():
        reads.append(_record(rs))
        if len(reads) == 2:  # the keeper's write lands
            lock.write_text(json.dumps({"state": "released"}) + "\n")
        return reads[-1].get("state") == "released"

    _wait_for(poll)
    assert reads == [{}, {}, {"state": "released"}]


KILLED_WRITER = """
import importlib.util, os, signal, sys
script, path, step, record = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("heavy_slot", script)
hs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hs)
real = getattr(os, step)
def last(*args):
    real(*args)
    os.kill(os.getpid(), signal.SIGKILL)
setattr(os, step, last)
hs._write(os.open(path, os.O_RDWR), hs.json.loads(record))
"""


@pytest.mark.parametrize("step", ["ftruncate", "pwrite"])
@pytest.mark.parametrize("cgroup", ["", "/a/much/longer/path" * 5], ids=["shorter", "longer"])
def test_a_writer_killed_in_the_middle_leaves_a_whole_record(tmp_path, step, cgroup):
    """The keeper closes the record of a runner killed while it rewrote it. An
    emptied one named no unit, so the kill was recorded nowhere (#2845)."""
    hs = load_lib_module("heavy-slot")
    old = {"state": "held", "unit": "heavy-render-x-1", "cgroup": "/a/path"}
    new = {**old, "cgroup": cgroup}
    path = tmp_path / "slot-0.lock"
    path.write_text(json.dumps(old, sort_keys=True) + "\n")
    writer = subprocess.run([sys.executable, "-I", "-c", KILLED_WRITER, str(WRAPPER), str(path),
                             step, json.dumps(new)], capture_output=True, text=True, timeout=60)
    assert writer.returncode == -signal.SIGKILL, writer.stderr
    fd = os.open(path, os.O_RDWR)
    try:
        assert hs._read(fd) in (old, new), path.read_text()
        assert _record(SimpleNamespace(state=tmp_path)) in (old, new)  # and any other reader
        hs._write(fd, {"state": "released"})  # the keeper's own write leaves nothing of it
        assert path.read_text() == '{"state": "released"}\n'
    finally:
        os.close(fd)


# --- the lines themselves ---------------------------------------------------------

def test_the_shipped_lines_and_their_edges():
    """The primary host's ruled lines (2026-10-19) are the defaults, and each
    is read in the direction the rule states: a start line holds AT its number,
    a stop line is crossed only PAST it."""
    hs = load_lib_module("heavy-slot")
    lines = dict(hs.RENDER_LINES)
    assert {k: lines[k] for k in ("start_mib", "start_load1", "stop_mib", "stop_load5", "stop_load1")} == {
        "start_mib": 4820, "start_load1": 16, "stop_mib": 3800, "stop_load5": 25, "stop_load1": 40}

    def at(mem, load1=2.0, load5=2.0):
        return {"mem_available_mib": mem, "load1": load1, "load5": load5}

    assert hs._gate_refusal(at(4820), lines) is None
    assert hs._gate_refusal(at(4819), lines)
    assert hs._gate_refusal(at(6000, load1=15.99), lines) is None
    assert hs._gate_refusal(at(6000, load1=16.0), lines)
    assert hs._gate_refusal(at(6000, load5=25.01), lines)  # past a stop line: it would die at once
    assert hs._breach(at(3800), lines) is None
    assert hs._breach(at(3799), lines)[0] == "stop_mib"
    assert hs._breach(at(6000, load5=25.0), lines) is None
    assert hs._breach(at(6000, load5=25.01), lines)[0] == "stop_load5"
    assert hs._breach(at(6000, load1=40.0), lines) is None
    assert hs._breach(at(6000, load1=40.01), lines)[0] == "stop_load1"


# --- refused before anything starts --------------------------------------------------

@needs_linux
@pytest.mark.parametrize("mem, load1, load5, says", [
    (4189, 2.0, 2.0, "MemAvailable 4189 MiB"),   # the reading a render once started at
    (6000, 16.0, 2.0, "load1 16.00"),
    (6000, 2.0, 25.5, "load5 25.50"),            # already past a stop line
])
def test_refused_outside_the_start_line(rs, mem, load1, load5, says):
    _readings(rs.proc, mem, load1, load5)
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr
    assert says in r.stderr, r.stderr
    refused = _of(rs, "heavy_slot_refused")
    assert len(refused) == 1, _events(rs)
    assert refused[0]["where"] == "gate" and refused[0]["profile"] == "render"
    assert refused[0]["readings"] == {"mem_available_mib": mem, "load1": load1, "load5": load5}
    assert _of(rs, "heavy_slot_acquired") == []
    assert not (rs.state / "slot-0.lock").exists()  # the slot was never taken
    queue = rs.state / "queue.lock"
    assert not queue.exists() or json.loads(queue.read_text() or "{}").get("tickets", []) == []


@needs_linux
def test_a_refusal_through_a_pipe_still_starts_nothing(rs):
    """`runner ... | tail` gives the pipeline tail's status: the shell's rule, not
    the runner's. What the caller cannot lose is the refusal itself: the gate is
    read in the process that would start the job, so a closed gate starts
    nothing whatever becomes of the status; the refusal is on stderr, which the
    pipe does not take, and is the last line through `2>&1 |`; and it is
    recorded each time."""
    _readings(rs.proc, 4189)
    env = {**rs.env, "W": str(WRAPPER)}
    job = """"$W" run --profile render -- sh -c 'touch "$STUB_DIR/ran"'"""
    plain = subprocess.run(["bash", "-c", job + ' | tail -n 5; echo "pipeline=$?"'],
                           env=env, capture_output=True, text=True, timeout=60)
    assert "pipeline=0" in plain.stdout, plain.stdout
    assert "NOT RUN" in plain.stderr and "4189 MiB" in plain.stderr, plain.stderr
    merged = subprocess.run(["bash", "-c", job + ' 2>&1 | tail -n 5; echo "pipeline=$?"'],
                            env=env, capture_output=True, text=True, timeout=60)
    out = [line for line in merged.stdout.splitlines() if line.strip()]
    assert out[-1] == "pipeline=0" and out[-2].startswith("heavy-slot: NOT RUN"), merged.stdout
    strict = subprocess.run(["bash", "-c", "set -o pipefail; " + job + ' | tail -n 5; echo "pipeline=$?"'],
                            env=env, capture_output=True, text=True, timeout=60)
    assert f"pipeline={EX_TEMPFAIL}" in strict.stdout, strict.stdout
    assert not (rs.tmp / "ran").exists()
    assert [d["where"] for d in _of(rs, "heavy_slot_refused")] == ["gate"] * 3


@needs_linux
def test_the_host_sets_its_own_lines(rs):
    (rs.state / "render-lines").write_text("poll_s = 0.1\nstart_mib = 7000\n")
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL, r.stderr
    assert "7000 MiB" in r.stderr and not (rs.tmp / "ran").exists()


@needs_linux
@pytest.mark.parametrize("text", ["start_mib = lots\n", "start_mb = 4820\n", "poll_s = 0\n", "stop_mib\n"])
def test_a_lines_file_it_cannot_read_refuses(rs, text):
    (rs.state / "render-lines").write_text(text)
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert "render-lines" in r.stderr and _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr


@pytest.mark.parametrize("text, said", [
    ("stop_mib = 2999\n", "stop_mib_floor"),  # under this host's floor
    ("stop_mib_floor = 3900\n", "stop_mib_floor"),  # a floor over this host's line
    ("poll_s = 6.5\n", "notice_within_s"),  # one reading is a render's notice
    ("notice_within_s = 1\n", "notice_within_s"),
    ("stop = off\n", "names no render line"),  # a render has no off line
])
def test_a_lines_file_outside_its_bounds_is_refused(tmp_path, text, said):
    """The render keeps the plain run's bounds where the two share a line (#2790)."""
    hs = load_lib_module("heavy-slot")
    (tmp_path / "render-lines").write_text(text)
    with pytest.raises(hs.LinesError) as refused:
        hs.render_lines(tmp_path)
    assert said in str(refused.value)


@needs_linux
def test_a_lines_file_outside_its_bounds_refuses_the_render(rs):
    (rs.state / "render-lines").write_text("poll_s = 6.5\n")
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert "breaks its bounds" in r.stderr and "notice_within_s" in r.stderr, r.stderr
    assert _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr


def test_an_unknown_profile_is_refused(rs):
    r = subprocess.run([str(WRAPPER), "run", "--profile", "nope", "--", "sh", "-c", 'touch "$STUB_DIR/ran"'],
                       env=rs.env, capture_output=True, text=True, timeout=60)
    assert r.returncode == EX_REFUSED and "unknown profile" in r.stderr, r.stderr
    assert not (rs.tmp / "ran").exists()


@pytest.mark.skipif(LINUX, reason="checks a host with no systemd")
def test_refused_where_there_is_no_systemd(rs):
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED and "systemd user scope" in r.stderr, r.stderr
    assert not (rs.tmp / "ran").exists()


@needs_linux
def test_no_scope_no_render(rs):
    """A scope that cannot be made (no user manager, say) starts nothing, and
    the slot it took is released with the reason."""
    fake = rs.tmp / "bin" / "systemd-run"
    fake.write_text("#!/bin/sh\necho 'Failed to connect to bus: No medium found' >&2\nexit 1\n")
    fake.chmod(0o755)
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED, r.stderr
    assert not (rs.tmp / "ran").exists()
    rec = _record(rs)
    assert rec["state"] == "released" and rec["ended"] == "not-started", rec
    assert _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr
    assert [d["ended"] for d in _of(rs, "heavy_slot_released")] == ["not-started"]
    (row,) = _of(rs, "heavy_slot_released")
    # the start's reading, and no PSS: none was read, so it is left out, never 0 (#1645)
    assert row["peak"] == {"mem_available_mib_start": 6000, "mem_available_mib_low": 6000,
                           "load1_high": 2.0, "load5_high": 2.0, "readings": 1}
    assert row["waited_s"] == 0


@needs_linux
def test_a_render_waits_its_turn_in_the_queue(rs):
    """The slot part of the gate is the slot's own queue, never a look at it."""
    import fcntl

    (rs.state / "slot-0.lock").write_text(json.dumps({
        "state": "held", "fleet": "otherfleet", "bot": "beta", "shape": "pytest", "tool": "pytest",
        "started_epoch": int(time.time()), "started_at": "2026-10-19T00:00:00Z"}))
    fd = os.open(rs.state / "slot-0.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    finally:
        os.close(fd)
    assert r.returncode == EX_TEMPFAIL, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert "otherfleet/beta" in r.stderr, r.stderr
    refused = _of(rs, "heavy_slot_refused")
    assert len(refused) == 1 and refused[0]["where"] == "wrapper" and refused[0]["profile"] == "render"
    assert refused[0]["ticket"]["bot"] == "alpha"


# --- in a scope -------------------------------------------------------------------------

@needs_linux
def test_a_render_runs_in_its_own_scope_with_the_session_bus_cut(rs, user_scope):
    r = _render(rs, "sh", "-c",
                'sed -n "s/^0:://p" /proc/self/cgroup > "$STUB_DIR/cgroup"; '
                'printf %s "$DBUS_SESSION_BUS_ADDRESS" > "$STUB_DIR/bus"')
    assert r.returncode == 0, r.stderr
    rec = _record(rs)
    assert rec["profile"] == "render" and rec["state"] == "released"
    assert rec["ended"] == "done" and rec["exit"] == 0
    assert (rs.tmp / "cgroup").read_text().strip() == rec["cgroup"]
    assert rec["cgroup"].endswith(f"/{rec['unit']}.scope")
    assert (rs.tmp / "bus").read_text() == "unix:path=/nonexistent"
    assert rec["peak"]["mem_available_mib_start"] == 6000 and rec["peak"]["mem_available_mib_low"] == 6000
    acquired, released = _of(rs, "heavy_slot_acquired"), _of(rs, "heavy_slot_released")
    assert acquired[0]["profile"] == "render" and acquired[0]["unit"] == rec["unit"]
    assert acquired[0]["readings"] == {"mem_available_mib": 6000, "load1": 2.0, "load5": 2.0}
    assert released[0]["ended"] == "done" and released[0]["peak"] == rec["peak"]
    assert released[0]["waited_s"] == rec["waited_s"] == 0  # a free slot, no ticket (#1645)
    assert _of(rs, "heavy_slot_stopped") == []
    assert "render done" in _last_line(r.stderr), r.stderr
    # nothing left behind: systemd removes the emptied scope's cgroup on its own time
    _wait_for(lambda: not Path(f"/sys/fs/cgroup{rec['cgroup']}").exists(), timeout=10)


@needs_linux
def test_a_browser_exec_failure_releases_the_render_with_its_cause(rs, user_scope):
    _stub(rs, "chromium", "invalid executable\n")
    # An exec search can continue past this file to an installed Chromium.
    command = rs.tmp / "bin" / "chromium"
    r = _render(rs, str(command), "about:blank")
    cause = f"chromium: cannot execute: {os.strerror(errno.ENOEXEC)}"
    assert r.returncode == EX_REFUSED and "Traceback" not in r.stderr, r.stderr
    assert _last_line(r.stderr).endswith(cause)
    record = _record(rs)
    assert (record["state"], record["ended"], record["exit"]) == ("released", "not-started", EX_REFUSED)
    (row,) = _of(rs, "heavy_slot_released")
    assert (row["ended"], row["exit"], row["stop"]["reading"]) == ("not-started", EX_REFUSED, cause)


@needs_linux
def test_a_render_s_job_runs_with_no_new_privs(rs, user_scope):
    """Through the runner and a real scope, the keeper's flag reaches the job: it
    reads its own NoNewPrivs as 1."""
    if _flag_already_set():
        pytest.skip("this test already runs with no_new_privs set, so the job's flag "
                    "cannot show the keeper's")
    r = _render(rs, "sh", "-c", 'grep "^NoNewPrivs:" /proc/self/status > "$STUB_DIR/flag"')
    assert r.returncode == 0, r.stderr
    assert (rs.tmp / "flag").read_text().split() == ["NoNewPrivs:", "1"]


@needs_linux
def test_through_a_pipe_an_open_gate_runs_the_job(rs, user_scope):
    """The pipe test's positive control: the same pipeline, the gate open."""
    env = {**rs.env, "W": str(WRAPPER)}
    out = subprocess.run(["bash", "-c", """"$W" run --profile render -- sh -c 'touch "$STUB_DIR/ran"' | tail -n 5"""],
                         env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and (rs.tmp / "ran").exists(), out.stderr


@needs_linux
def test_the_job_cannot_reach_the_session_bus(rs, user_scope):
    """Unset, the variable is no cut at all: libdbus falls back to
    $XDG_RUNTIME_DIR/bus. So the profile points it at nothing."""
    if shutil.which("dbus-send") is None:
        pytest.skip("no dbus-send here")
    probe = ["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.DBus",
             "/org/freedesktop/DBus", "org.freedesktop.DBus.GetId"]
    if subprocess.run(probe, env=rs.env, capture_output=True, timeout=30).returncode != 0:
        pytest.skip("no session bus to cut here")
    unset = {k: v for k, v in rs.env.items() if k != "DBUS_SESSION_BUS_ADDRESS"}
    assert subprocess.run(probe, env=unset, capture_output=True, timeout=30).returncode == 0
    r = _render(rs, "sh", "-c", " ".join(probe) + '; echo "rc=$?" > "$STUB_DIR/rc"')
    assert r.returncode == 0, r.stderr
    assert (rs.tmp / "rc").read_text().strip() != "rc=0"


@needs_linux
@pytest.mark.parametrize("cross, line, says", [
    ("3700 2 2", "stop_mib", "MemAvailable 3700 MiB"),
    ("6000 2 25.5", "stop_load5", "load5 25.50"),
    ("6000 40.5 2", "stop_load1", "load1 40.50"),
])
def test_killed_when_a_reading_crosses_a_stop_line(rs, user_scope, cross, line, says):
    job = ('setsid sleep 300 & echo $! > "$STUB_DIR/detached"; touch "$STUB_DIR/started"; '
           f'cross {cross}; sleep 300')
    began = time.monotonic()
    r = _render(rs, "sh", "-c", job)
    assert r.returncode == EX_STOPPED, r.stderr
    assert time.monotonic() - began < 30
    assert (rs.tmp / "started").exists()
    detached = int((rs.tmp / "detached").read_text())
    assert not _alive(detached), "a detached child outlived its scope"
    rec = _record(rs)
    assert rec["state"] == "released" and rec["ended"] == "killed", rec
    assert rec["stop"]["line"] == line and says in rec["stop"]["reading"], rec["stop"]
    stopped = _of(rs, "heavy_slot_stopped")
    assert len(stopped) == 1 and stopped[0]["line"] == line and stopped[0]["unit"] == rec["unit"]
    assert [d["ended"] for d in _of(rs, "heavy_slot_released")] == ["killed"]
    assert "KILLED" in _last_line(r.stderr) and says in _last_line(r.stderr), r.stderr
    _wait_for(lambda: not Path(f"/sys/fs/cgroup{rec['cgroup']}").exists(), timeout=10)
    status = subprocess.run([str(WRAPPER), "status"], env=rs.env, capture_output=True, text=True, timeout=60)
    assert "render killed" in status.stdout and says in status.stdout, status.stdout
    # the kill is the retry rule's: with the readings back inside the lines, the next render is refused
    _readings(rs.proc, 6000)
    again = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert again.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), again.stderr
    assert _refused_at(rs) == ["retry"], _events(rs)
    assert [(e["kind"], e["line"], e["by"]) for e in _render_record(rs)] == [("kill", line, "runner")]


@needs_linux
def test_a_process_that_left_the_scope_is_killed_with_it(rs, user_scope):
    """With the bus cut, `systemd-run --user` still reaches the manager (its
    private socket) and can move a child into a scope of its own. Found by its
    parent link, that escapee is killed with the scope."""
    job = ('systemd-run --user --scope --quiet --collect -- sleep 301 & echo $! > "$STUB_DIR/escapee"; '
           'sleep 1; cross 3700 2 2; sleep 300')
    r = _render(rs, "sh", "-c", job)
    assert r.returncode == EX_STOPPED, r.stderr
    escapee = int((rs.tmp / "escapee").read_text())
    _wait_for(lambda: not _alive(escapee), timeout=10)
    assert _record(rs)["escapees"] >= 1


@needs_linux
def test_a_render_past_its_time_limit_is_killed(rs, user_scope):
    (rs.state / "render-lines").write_text("poll_s = 0.1\nmax_minutes = 0.02\n")
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/started"; sleep 300')
    assert r.returncode == EX_STOPPED, r.stderr
    rec = _record(rs)
    assert rec["ended"] == "killed" and rec["stop"]["line"] == "max_minutes", rec


@needs_linux
def test_the_scope_dies_with_its_runner(rs, user_scope):
    """SIGKILL leaves the runner no last act, so the scope's keeper does it: the
    kernel tells it its parent died, and it kills the scope and records why."""
    p = subprocess.Popen([str(WRAPPER), "run", "--profile", "render", "--", "sh", "-c",
                          'setsid sleep 300 & echo $! > "$STUB_DIR/detached"; touch "$STUB_DIR/started"; sleep 300'],
                         env=rs.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(lambda: (rs.tmp / "started").exists() and (rs.tmp / "detached").exists())
        detached = int((rs.tmp / "detached").read_text())
        p.send_signal(signal.SIGKILL)
        p.communicate(timeout=30)
        _wait_for(lambda: not _alive(detached), timeout=10)
        rec = _wait_for(lambda: _record(rs) if _record(rs).get("state") == "released" else None, timeout=10)
        assert rec["ended"] == "killed" and rec["stop"]["line"] == "runner", rec
        # on the plane too, as a stop the runner makes is: a count of kills reads these rows
        stopped = _wait_for(lambda: _of(rs, "heavy_slot_stopped"), timeout=10)
        assert len(stopped) == 1 and stopped[0]["line"] == "runner" and stopped[0]["unit"] == rec["unit"], _events(rs)
        assert [d["ended"] for d in _of(rs, "heavy_slot_released")] == ["killed"], _events(rs)
        (row,) = _of(rs, "heavy_slot_released")
        # the keeper has the record's start reading and wait; the runner held the rest (#1645)
        assert row["peak"] == {"mem_available_mib_start": 6000} and row["waited_s"] == 0
        assert [e["by"] for e in _render_record(rs)] == ["keeper"]
        again = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
        assert again.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), again.stderr
        assert _refused_at(rs) == ["retry"], _events(rs)
    finally:
        if p.poll() is None:
            p.kill()


@needs_linux
def test_the_keepers_events_reach_the_door_before_its_scope_dies(rs, user_scope):
    """The keeper's events go through the real door, emit_fleet_event in a shell
    of its own, and that shell runs in the scope the keeper is about to kill. A
    copy of the runner beside a stand-in lib-common, whose door takes half a
    second and then writes what reached it, shows the keeper waits for them: an
    event sent off without waiting dies with the scope."""
    rt = rs.tmp / "rt"
    rt.mkdir()
    shutil.copy2(WRAPPER, rt / "heavy-slot.py")
    (rt / "lib-common.sh").write_text(
        'emit_fleet_event() { sleep 0.5; printf "%s\\n" "$1" >> "$STUB_DIR/door"; }\n')
    env = {k: v for k, v in rs.env.items() if k not in ("HEAVY_SLOT_EVENTS_FILE", "PLANE_EMIT_DISABLED")}
    p = subprocess.Popen([str(rt / "heavy-slot.py"), "run", "--profile", "render", "--", "sh", "-c",
                          'touch "$STUB_DIR/started"; sleep 300'],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(lambda: (rs.tmp / "started").exists())
        p.send_signal(signal.SIGKILL)
        p.communicate(timeout=60)
        door = rs.tmp / "door"
        reached = _wait_for(lambda: door.exists() and "heavy_slot_released" in door.read_text()
                            and door.read_text().split(), timeout=20)
        assert "heavy_slot_stopped" in reached, reached
    finally:
        if p.poll() is None:
            p.kill()


@needs_linux
def test_a_signal_to_the_runner_ends_the_render_first(rs, user_scope):
    p = subprocess.Popen([str(WRAPPER), "run", "--profile", "render", "--", "sh", "-c",
                          'setsid sleep 300 & echo $! > "$STUB_DIR/detached"; touch "$STUB_DIR/started"; sleep 300'],
                         env=rs.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _wait_for(lambda: (rs.tmp / "started").exists() and (rs.tmp / "detached").exists())
        detached = int((rs.tmp / "detached").read_text())
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=30)
        assert p.returncode == -signal.SIGTERM
        assert not _alive(detached)
        rec = _record(rs)
        assert rec["ended"] == "killed" and rec["stop"]["line"] == "signal", rec
    finally:
        if p.poll() is None:
            p.kill()


# --- the retry rule (the render rule, 2026-10-19) ---------------------------------------
# Under the start line, a render the rule lets through is refused at the gate
# instead (`where: gate`), so these need no scope.

@needs_linux
@pytest.mark.parametrize("minutes_ago, refused", [(29, True), (31, False)])
def test_no_render_starts_for_30_minutes_after_a_kill(rs, minutes_ago, refused):
    _readings(rs.proc, 4189)
    killed = time.time() - minutes_ago * 60
    _write_render_record(rs, _kill(killed))
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), r.stderr
    if refused:
        assert _refused_at(rs) == ["retry"], _events(rs)
        assert f"may start again at {time.strftime('%H:%M', time.gmtime(killed + 30 * 60))}" in r.stderr, r.stderr
        assert _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr
    else:
        assert _refused_at(rs) == ["gate"], _events(rs)
    assert not (rs.state / "slot-0.lock").exists()  # refused before the slot was asked for


@needs_linux
def test_the_rule_reads_the_last_runs_record_too(rs):
    """A kill the render record lacks (its write failed) is still in the slot's
    record until another job replaces it."""
    _readings(rs.proc, 4189)
    killed = time.time() - 5 * 60
    (rs.state / "slot-0.lock").write_text(json.dumps({
        "state": "released", "profile": "render", "ended": "killed", "unit": "heavy-render-x-1",
        "fleet": "otherfleet", "bot": "beta", "shape": "node", "tool": "node",
        "started_epoch": int(killed) - 60, "released_epoch": killed,
        "stop": {"line": "stop_mib", "reading": "MemAvailable 3700 MiB, under 3800 MiB"}}))
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), r.stderr
    assert _refused_at(rs) == ["retry"], _events(rs)


@needs_linux
def test_two_kills_in_one_local_day_hold_renders_until_the_manager_lifts_the_hold(rs):
    """Three days on the hold stands: time passing never lifts it. A worker
    cannot lift it; the manager can, and the lift records who lifted it."""
    _readings(rs.proc, 4189)
    day = _noon(3)
    _write_render_record(rs, _kill(day), _kill(day + 600, "runner", "keeper"))
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED and not (rs.tmp / "ran").exists(), r.stderr
    assert "on hold" in r.stderr and "lift-hold" in r.stderr, r.stderr
    assert time.strftime("%Y-%m-%d", time.gmtime(day)) in r.stderr, r.stderr
    assert _refused_at(rs) == ["hold"], _events(rs)

    manager = {**rs.env, "MANAGER_TMUX": "alpha"}
    worker = _lift(rs, "--by", "alpha", "--reason", "my render", env={**rs.env, "MANAGER_TMUX": "boss"})
    assert worker.returncode == 1 and "manager" in worker.stderr, worker.stderr
    assert _lift(rs, env=manager).returncode == 2  # who lifts it must be named
    assert len(_render_record(rs)) == 2  # neither recorded anything
    lifted = _lift(rs, "--by", "alpha", "--reason", "host checked", env=manager)
    assert lifted.returncode == 0, lifted.stderr
    lift = _render_record(rs)[-1]
    assert (lift["kind"], lift["by"], lift["reason"]) == ("lift", "alpha", "host checked"), lift
    assert [d["by"] for d in _of(rs, "heavy_slot_hold_lifted")] == ["alpha"], _events(rs)

    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), r.stderr
    assert _refused_at(rs) == ["hold", "gate"], _events(rs)
    assert _lift(rs, "--by", "alpha", env=manager).returncode == 1  # nothing left to lift


@needs_linux
def test_the_operator_lifts_a_hold_from_a_shell_of_their_own(rs):
    day = _noon(1)
    _write_render_record(rs, _kill(day), _kill(day + 60))
    operator = {k: v for k, v in rs.env.items() if k not in ("BOT_ID", "FLEET_NAME")}
    lifted = _lift(rs, "--by", "the operator", env=operator)
    assert lifted.returncode == 0, lifted.stderr
    assert _render_record(rs)[-1]["by"] == "the operator"


@needs_linux
def test_kills_on_different_local_days_do_not_hold(rs):
    _readings(rs.proc, 4189)
    _write_render_record(rs, _kill(_noon(3)), _kill(_noon(2)))
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL and not (rs.tmp / "ran").exists(), r.stderr
    assert _refused_at(rs) == ["gate"], _events(rs)


@needs_linux
def test_a_lift_starts_the_count_again(rs):
    """After a lift, one more kill that day does not hold renders; a second does."""
    _readings(rs.proc, 4189)
    day = _noon(2)
    lift = {"kind": "lift", "epoch": day + 1200, "at": "", "by": "alpha", "reason": ""}
    _write_render_record(rs, _kill(day), _kill(day + 600), lift, _kill(day + 1800))
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_TEMPFAIL and _refused_at(rs) == ["gate"], (r.stderr, _events(rs))
    with (rs.state / "render-record").open("a") as fh:
        fh.write(json.dumps(_kill(day + 2400)) + "\n")
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED and _refused_at(rs) == ["gate", "hold"], (r.stderr, _events(rs))
    assert not (rs.tmp / "ran").exists()


@needs_linux
@pytest.mark.parametrize("text", ["not json\n", '{"kind": "kill"}\n', '{"kind": "nap", "epoch": 1}\n'])
def test_a_render_record_it_cannot_read_refuses(rs, text):
    _readings(rs.proc, 4189)
    (rs.state / "render-record").write_text(text)
    r = _render(rs, "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED and not (rs.tmp / "ran").exists(), r.stderr
    assert "render-record" in r.stderr and _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr


# --- what a render reaches ------------------------------------------------------
# A render reaches only its page's own origin: the profile composes the browser's
# command line with its background networking off and every connection pointed at the
# run's proxy, whatever the caller passed, and refuses a browser run whose page it
# cannot tell. A script starts a browser of its own and is not kept to it: it runs as given,
# reach "open". None of these starts a scope: a composition is a function, a refusal
# comes before the slot, and a systemd-run that cannot make a scope still shows the
# command the keeper would have started.

hs_page = load_lib_module("heavy-slot")
PAGE_MAP = "--host-resolver-rules=MAP * ^NOTFOUND"
PORT = 41000  # a proxy port, for a composition
PROXY_MAP = PAGE_MAP + ", EXCLUDE 127.0.0.1"
PROXY = [f"--proxy-server=http://127.0.0.1:{PORT}", "--proxy-bypass-list=<-loopback>"]
# a systemd-run that records what it was asked to start and makes no scope
FAKE_SCOPE = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_DIR/systemd-run-argv"
echo 'Failed to connect to bus: No medium found' >&2
exit 1
"""
# a browser that records the command line it was given
STUB_BROWSER = """#!/bin/bash
printf '%s\\n' "$@" > "$STUB_DIR/browser-argv"
exec -a chromium "$STUB_CHROMIUM" -I -c 'import time; time.sleep(1)' "$@"
"""


def _composed(*argv: str, allow: str = None):
    return hs_page.compose_render(list(argv), allow, PORT)[:3]


def _origins(*argv: str, allow: str = None) -> list:
    return hs_page.compose_render(list(argv), allow, PORT)[3]


def _proxy_port(argv: list) -> int:
    (word,) = _switches(argv, "--proxy-server")
    return int(word.rsplit(":", 1)[1])


def _proxy_host(argv: list) -> str:
    (word,) = _switches(argv, "--proxy-server")
    return word.split("//", 1)[1].rsplit(":", 1)[0]


def _switches(out: list, name: str) -> list:
    return [w for w in out if w.split("=", 1)[0] == name]


def _stub(rs, name: str, text: str) -> None:
    path = rs.tmp / "bin" / name
    path.write_text(text)
    path.chmod(0o755)


def _launcher_order(argv: list) -> list:
    """The command line as Debian's chromium wrapper passes it on: each switch before
    the first other word moves to the end, in order, and its own `--` is dropped
    (the wrapper's option loop)."""
    head, words, moved = argv[:1], list(argv[1:]), []
    while words and words[0].startswith("--") and words[0] != "--":
        moved.append(words.pop(0))
    if words[:1] == ["--"]:
        words.pop(0)
    return head + words + moved


def _wrapper(rs, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(WRAPPER), *args], env=rs.env, capture_output=True, text=True,
                          timeout=60)


def test_a_page_reaches_its_origin_through_the_run_s_proxy_and_nothing_else():
    out, reach, dropped = _composed("chromium", "--headless", "--dump-dom",
                                    "http://127.0.0.1:8000/p")
    assert reach == "page-origin" and dropped == []
    assert out[:4] == ["chromium", "--headless", "--dump-dom", "http://127.0.0.1:8000/p"]
    assert _switches(out, "--host-resolver-rules") == [PROXY_MAP]
    assert [w for w in out if w.startswith("--proxy-")] == PROXY
    assert "--no-proxy-server" not in out
    for flag in hs_page.RENDER_QUIET:
        assert out.count(flag) == (flag != "--no-proxy-server"), flag
    (features,) = _switches(out, "--disable-features")
    assert set(features.split("=", 1)[1].split(",")) == set(hs_page.RENDER_DISABLED_FEATURES)
    assert _origins("chromium", "http://127.0.0.1:8000/p") == [("http", "127.0.0.1", 8000)]
    with pytest.raises(ValueError):  # a page render needs its proxy's port
        hs_page.compose_render(["chromium", "http://127.0.0.1:8000/p"])


def test_the_profile_s_switches_hold_whatever_the_caller_passes():
    """A caller's copy of a switch the profile sets is dropped, never merely
    outranked: a launcher may reorder the command line, so the last copy need not
    be the profile's. The caller's own disabled features are kept in the one list."""
    out, reach, dropped = _composed(
        "chromium", "--host-resolver-rules=MAP * 192.0.2.1", "-host-rules=MAP * 192.0.2.1",
        "--force-webrtc-ip-handling-policy=default", "--webrtc-ip-handling-policy=default",
        "--disable-features=Foo,Translate", "--no-proxy-server", "--proxy-pac-url=data:,x",
        "--proxy-auto-detect", "--proxy-server=http://192.0.2.1:3128", "--proxy-bypass-list=*",
        "--disable-background-networking", "--enable-features=MediaRouter",
        "https://example.com/")
    assert reach == "page-origin"
    assert dropped == ["force-webrtc-ip-handling-policy", "host-resolver-rules", "host-rules",
                       "no-proxy-server", "proxy-auto-detect", "proxy-bypass-list",
                       "proxy-pac-url", "proxy-server", "webrtc-ip-handling-policy"]
    assert _switches(out, "--host-resolver-rules") == [PROXY_MAP]
    assert [w for w in out if w.startswith(("--proxy-", "--no-proxy"))] == PROXY
    assert not [w for w in out if w.split("=", 1)[0] in ("-host-rules", "--host-rules")]
    for policy in ("--webrtc-ip-handling-policy", "--force-webrtc-ip-handling-policy"):
        assert _switches(out, policy) == [policy + "=disable_non_proxied_udp"]
    (features,) = _switches(out, "--disable-features")
    names = features.split("=", 1)[1].split(",")
    assert names[:2] == ["Foo", "Translate"] and len(names) == len(set(names))
    assert set(hs_page.RENDER_DISABLED_FEATURES) <= set(names)
    assert out.count("--disable-background-networking") == 1
    # kept as given: Chromium applies the disables first, so MediaRouter stays off
    assert "--enable-features=MediaRouter" in out


def test_the_browser_s_own_startup_requests_are_turned_off():
    """Chromium 147 starts requests of its own at startup: the network time, AI
    Mode's eligibility check, a preconnect to the default search engine and the
    account reconcilor's account list. A render's browser starts with each off."""
    out, _, dropped = _composed("chromium", "--headless", "--dump-dom",
                                "http://127.0.0.1:8000/p")
    assert dropped == []
    (features,) = _switches(out, "--disable-features")
    names = features.split("=", 1)[1].split(",")
    for name in ("NetworkTimeServiceQuerying", "AimEnabled", "PreconnectToSearch"):
        assert names.count(name) == 1, name
    assert _switches(out, "--allow-browser-signin") == ["--allow-browser-signin=false"]


def test_a_caller_s_browser_sign_in_switch_is_dropped():
    out, _, dropped = _composed("chromium", "--allow-browser-signin=true",
                                "https://example.com/")
    assert dropped == ["allow-browser-signin"]
    assert _switches(out, "--allow-browser-signin") == ["--allow-browser-signin=false"]


def test_the_profile_s_switches_go_before_a_switch_terminator():
    out, _, _ = _composed("chromium", "--headless", "--", "https://example.com/")
    assert out[-2:] == ["--", "https://example.com/"]
    assert _switches(out, "--host-resolver-rules") == [PROXY_MAP]
    assert out.index(PROXY[0]) < out.index("--")


@pytest.mark.parametrize("head", [["timeout", "-k", "10", "90"], ["env", "LANG=C"],
                                  ["nice", "-n", "5"]])
def test_a_runner_in_front_of_the_browser_stays_in_front(head):
    out, reach, _ = _composed(*head, "/opt/browser/chromium", "--headless",
                              "https://example.com/")
    assert out[:len(head) + 3] == [*head, "/opt/browser/chromium", "--headless",
                                   "https://example.com/"]
    assert reach == "page-origin"


@pytest.mark.parametrize("page, origin", [
    ("https://Example.COM:8443/x", ("https", "example.com", 8443)),
    ("https://example.com/", ("https", "example.com", 443)),
    ("http://example.com/", ("http", "example.com", 80)),
    ("http://example.com:080/", ("http", "example.com", 80)),
    ("http://[::1]:9/", ("http", "::1", 9)),
    ("http://localhost:3000/", ("http", "localhost", 3000)),
    ("file:///srv/page.html", None),
    ("file://localhost/srv/page.html", None),
    ("/srv/a page.html", None),
    ("data:text/html,<p>a page</p>", None),
    ("about:blank", None),
])
def test_the_page_names_the_origin_the_render_reaches(page, origin):
    out, got, _ = _composed("chromium", "--headless", page)
    assert page in out
    if origin is None:  # no origin, no proxy: every host maps to nothing
        assert got == "no-host" and _origins("chromium", page) == []
        assert _switches(out, "--host-resolver-rules") == [PAGE_MAP]
        assert "--no-proxy-server" in out and not _switches(out, "--proxy-server")
    else:
        assert got == "page-origin" and _origins("chromium", page) == [origin]
        assert _switches(out, "--host-resolver-rules") == [PROXY_MAP]


@pytest.mark.parametrize("argv, why", [
    (["xargs", "chromium", "--headless"], "runner"),
    (["chromium", "--user-data-dir", "/srv/profile", "https://example.com/"], "pages"),
    (["chromium", "https://example.com/", "https://example.org/"], "pages"),
    (["chromium", "localhost:8000"], "page"),
    (["chromium", "page.html"], "page"),
    (["chromium", "example.com"], "page"),
    (["chromium", "ftp://example.com/"], "page"),
    (["chromium", "javascript:void(0)"], "page"),
    (["chromium", "https://user:pw@example.com/"], "page"),
    (["chromium", "https://example.com\\@example.org/"], "page"),
    (["chromium", "https://example.com:99999/"], "page"),
    (["chromium", "http://127.0.0.1:0/"], "page"),
    (["chromium", "file://example.org/srv/page.html"], "page"),
    (["chromium", "https://127.1/"], "host"),
    (["chromium", "https://bücher.example/"], "host"),
    (["chromium", "https://[::ffff:127.0.0.1]/"], "host"),
    (["chromium", "https://under_score.example/"], "host"),
])
def test_a_render_it_cannot_hold_to_its_page_is_refused(argv, why):
    with pytest.raises(hs_page.RenderRefused) as refused:
        hs_page.compose_render(argv)
    assert refused.value.why == why, str(refused.value)


@pytest.mark.parametrize("allow, more, reach", [
    ("https://CDN.example.net", [("https", "cdn.example.net", 443)], "page-origin+allow"),
    ("https://cdn.example.net/", [("https", "cdn.example.net", 443)], "page-origin+allow"),
    ("http://cdn.example.net:8080", [("http", "cdn.example.net", 8080)], "page-origin+allow"),
    ("https://[::1]:8443", [("https", "::1", 8443)], "page-origin+allow"),
    ("https://example.com", [], "page-origin"),  # the page's own origin
    ("https://example.com:443", [], "page-origin"),
    # a bare host: its two default origins, and no other port
    ("cdn.example.net", [("https", "cdn.example.net", 443), ("http", "cdn.example.net", 80)],
     "page-origin+allow"),
    ("example.com", [("http", "example.com", 80)], "page-origin+allow"),
])
def test_one_more_origin_is_allowed_for_the_run(allow, more, reach):
    out, got, _ = _composed("chromium", "https://example.com/", allow=allow)
    assert got == reach
    assert _origins("chromium", "https://example.com/", allow=allow) == [
        ("https", "example.com", 443), *more]
    assert _switches(out, "--host-resolver-rules") == [PROXY_MAP]


@pytest.mark.parametrize("page, allow, why", [
    ("file:///srv/page.html", "example.com", "allow"),
    ("about:blank", "https://example.com", "allow"),
    ("https://example.com/", "*.example.net", "host"),
    ("https://example.com/", "example.net:443", "host"),
    ("https://example.com/", "", "host"),
    ("https://example.com/", "ftp://example.net", "allow"),
    ("https://example.com/", "wss://example.net", "allow"),
    ("https://example.com/", "https://example.net/path", "allow"),
    ("https://example.com/", "https://example.net/?q=1", "allow"),
    ("https://example.com/", "https://example.net?", "allow"),
    ("https://example.com/", "https://example.net#top", "allow"),
    ("https://example.com/", "https://user:pw@example.net", "allow"),
    ("https://example.com/", "https://example.net:0", "allow"),
    ("https://example.com/", "https://example.net:99999", "allow"),
    ("https://example.com/", "https://", "allow"),
    ("https://example.com/", "https://exa mple.net", "allow"),
    ("https://example.com/", "https://under_score.example", "host"),
])
def test_an_allow_names_one_origin_for_a_page_that_reaches_one(page, allow, why):
    with pytest.raises(hs_page.RenderRefused) as refused:
        hs_page.compose_render(["chromium", page], allow)
    assert refused.value.why == why, str(refused.value)


def test_a_browser_that_opens_no_page_reaches_no_host():
    """A version read opens no page: it is held to no host, and takes no allow."""
    out, reach, _ = _composed("chromium", "--version")
    assert reach == "no-host" and _switches(out, "--host-resolver-rules") == [PAGE_MAP]
    assert "--no-proxy-server" in out and not _switches(out, "--proxy-server")
    with pytest.raises(hs_page.RenderRefused) as refused:
        hs_page.compose_render(["chromium", "--version"], "example.com")
    assert refused.value.why == "allow"


@pytest.mark.parametrize("argv", [["node", "render.mjs", "https://example.com/"],
                                  ["sh", "-c", "chromium --headless https://example.com/"],
                                  ["python3", "-I", "render.py"]])
def test_a_script_is_not_kept_to_its_page(argv):
    """A script starts a browser of its own, which the profile cannot compose: it runs
    as given and is recorded as open, and an allow, which it could not use, is refused."""
    assert hs_page.compose_render(argv) == (argv, "open", [], [])
    with pytest.raises(hs_page.RenderRefused) as refused:
        hs_page.compose_render(argv, "example.com")
    assert refused.value.why == "allow"


def test_a_caller_s_own_host_map_never_outlasts_the_profile_s():
    """The shape a check render passes today: its own --host-resolver-rules before the
    page. The profile drops that copy, so after a launcher that moves every switch
    before the page to the end, the one map left is still the profile's."""
    argv = ["chromium", "--headless", "--user-data-dir=/srv/profile", "--virtual-time-budget=5000",
            "--host-resolver-rules=MAP * 127.0.0.1", "--window-size=1280,800",
            "--screenshot=/srv/out.png", "https://example.com/"]
    out, reach, dropped = _composed(*argv)
    assert reach == "page-origin" and dropped == ["host-resolver-rules"]
    passed_on = _launcher_order(out)
    assert _switches(passed_on, "--host-resolver-rules") == [PROXY_MAP]
    # without the drop, the caller's copy would be the last one, and the one kept
    naive = _launcher_order(argv + ["--host-resolver-rules=" + PAGE_MAP[22:]])
    assert _switches(naive, "--host-resolver-rules")[-1] == "--host-resolver-rules=MAP * 127.0.0.1"


def test_a_render_refused_for_its_page_starts_nothing_and_takes_no_ticket(rs):
    r = _render(rs, "chromium", "https://example.com/", "https://example.org/")
    assert r.returncode == EX_REFUSED and _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr
    assert "a render checks one" in r.stderr
    assert not (rs.state / "slot-0.lock").exists() and not (rs.state / "queue.lock").exists()
    # the plane row names the kind of refusal, never an argument
    assert _of(rs, "heavy_slot_refused") == [
        {"where": "page", "profile": "render", "shape": "chromium", "why": "pages"}]


@needs_linux
def test_a_script_render_runs_as_given_and_says_it_is_open(rs):
    _stub(rs, "systemd-run", FAKE_SCOPE)
    argv = ["node", "render.mjs", "https://example.com/"]
    r = _render(rs, *argv)
    assert r.returncode == EX_REFUSED, r.stderr  # the stub makes no scope
    assert "does not hold to its page" in r.stderr and "reach: open" in r.stderr, r.stderr
    given = (rs.tmp / "systemd-run-argv").read_text().splitlines()
    assert given[given.index("_keep") + 6:] == argv
    (acquired,) = _of(rs, "heavy_slot_acquired")
    assert acquired["reach"] == "open" and _record(rs)["reach"] == "open"


def test_managed_proxy_authorizes_tunnels_only_for_https_origins():
    host = "127.0.0.1"
    origins = [("http", host, 8000), ("https", host, 8443)]
    server = hs_page._ProxyServer(None, -1, -1, origins, 1, 2, https_tunnels_only=True)
    try:
        assert server.plain == {(host, 8000)}
        assert server.tunnels == {(host, 8443)}
    finally:
        server.sel.close()


def test_managed_https_tunnel_waits_for_the_browsers_tls_handshake():
    host = "127.0.0.1"
    with socket.create_server((host, 0)) as origin:
        port = origin.getsockname()[1]
        proxy = hs_page._RenderProxy(host, https_tunnels_only=True)
        proxy.origins = [("https", host, port)]

        def open_tunnel():
            client = HTTPConnection(host, proxy.port, timeout=5)
            client.set_tunnel(host, port)
            client.connect()
            return client

        try:
            assert proxy.start() is None
            client = open_tunnel()
            try:
                client.send(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                assert client.sock.recv(1) == b""
                assert not select.select([origin], [], [], 0)[0]
            finally:
                client.close()

            outgoing = ssl.MemoryBIO()
            tls = ssl.create_default_context().wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname="localhost")
            with pytest.raises(ssl.SSLWantReadError):
                tls.do_handshake()
            hello = outgoing.read()
            client = open_tunnel()
            try:
                client.send(hello[:3])
                assert not select.select([origin], [], [], 0.1)[0]
                client.send(hello[3:])
                origin.settimeout(5)
                with origin.accept()[0] as peer, peer.makefile("rb") as stream:
                    peer.settimeout(5)
                    assert stream.read(len(hello)) == hello
            finally:
                client.close()
        finally:
            proxy.stop()


def test_a_script_without_a_page_cannot_claim_a_host_allowance(rs):
    r = _wrapper(rs, "run", "--profile", "render", "--allow-host", "https://assets.example",
                 "--", "sh", "-c", 'touch "$STUB_DIR/ran"')
    assert r.returncode == EX_REFUSED and not (rs.tmp / "ran").exists(), r.stderr
    assert [(e["where"], e["why"]) for e in _of(rs, "heavy_slot_refused")] == [("page", "allow")]
    assert not (rs.state / "slot-0.lock").exists() and not (rs.state / "queue.lock").exists()


def test_a_host_can_require_a_declared_page_for_script_renders(rs):
    (rs.state / "require-script-page").touch()
    r = _render(rs, "touch", str(rs.tmp / "ran"))
    assert r.returncode == EX_REFUSED and "--page" in r.stderr, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert not (rs.state / "slot-0.lock").exists() and not (rs.state / "queue.lock").exists()


def test_allow_host_is_for_a_render(rs):
    r = _wrapper(rs, "run", "--allow-host", "example.net", "--", "pytest", "-q")
    assert r.returncode == EX_REFUSED and "--allow-host is for a render" in r.stderr, r.stderr
    assert not (rs.state / "slot-0.lock").exists()


@pytest.mark.parametrize(("options", "message"), [
    (["--page", "http://127.0.0.1:8000/"], "--page is for a render"),
    (["--profile", "render", "--page", "relative.html"], "relative.html"),
    (["--profile", "render", "--page", "about:blank", "--allow-host", "http://127.0.0.1:8000"],
     "--allow-host"),
    (["--profile", "render", "--page", "about:blank", "--page=about:blank"], "one --page"),
], ids=["plain-run", "relative-page", "allow-without-origin", "duplicate-page"])
def test_invalid_managed_render_options_start_nothing_and_take_no_ticket(rs, options, message):
    r = _wrapper(rs, "run", *options, "--", "touch", str(rs.tmp / "ran"))
    assert r.returncode == EX_REFUSED and message in r.stderr, r.stderr
    assert not (rs.tmp / "ran").exists()
    assert not (rs.state / "slot-0.lock").exists() and not (rs.state / "queue.lock").exists()


@pytest.mark.parametrize(("page", "allow", "origins", "reach"), [
    ("http://127.0.0.1:8000/render", "http://127.0.0.1:8001",
     ["http://127.0.0.1:8000", "http://127.0.0.1:8001"], "page-origin+allow"),
    ("about:blank", None, [], "no-host"),
    ("/project/page #1.html", None, [], "no-host"),
], ids=["declared-origins", "no-host", "local-file"])
def test_a_managed_script_requires_a_scope_and_uses_the_declared_page(rs, page, allow, origins, reach):
    _stub(rs, "systemd-run", FAKE_SCOPE)
    options = [f"--page={page}"]
    if allow is not None:
        options += ["--allow-host", allow]
    script = ["touch", str(rs.tmp / "ran")]
    r = _wrapper(rs, "run", "--profile", "render", *options, "--", *script)
    assert r.returncode == EX_REFUSED, r.stderr
    assert not (rs.tmp / "ran").exists()
    if LINUX:
        scope_argv = rs.tmp / "systemd-run-argv"
        assert scope_argv.exists(), r.stderr
        given = scope_argv.read_text().splitlines()
        at = given.index("--managed-script")
        managed = json.loads(given[at + 1])
        assert given[at + 2:] == ["--", *script]
        expected_url = "file:///project/page%20%231.html" if page.startswith("/") else page
        assert managed["page"] == expected_url
        assert "--headless" in managed["browser"] and "about:blank" in managed["browser"]
        if page != "about:blank":
            assert page not in managed["browser"]
        record = _record(rs)
        assert record["reach"] == reach
        if origins:
            assert record["proxy"]["origins"] == origins
            assert managed["host"] == _proxy_host(managed["browser"])
            assert managed["port"] == _proxy_port(managed["browser"])
        else:
            assert "proxy" not in record
            assert managed["host"] is None and managed["port"] is None
    else:
        assert "systemd" in r.stderr, r.stderr


def test_a_render_takes_one_allow(rs):
    r = _wrapper(rs, "run", "--profile", "render", "--allow-host", "example.net",
                 "--allow-host=example.org", "--", "chromium", "https://example.com/")
    assert r.returncode == EX_REFUSED and "one --allow-host" in r.stderr, r.stderr
    assert [e["why"] for e in _of(rs, "heavy_slot_refused")] == ["allow"]


@needs_linux
def test_the_scope_is_asked_to_start_the_composed_command(rs):
    _stub(rs, "systemd-run", FAKE_SCOPE)
    argv = ["chromium", "--headless", "--host-resolver-rules=MAP * 192.0.2.1", "--dump-dom",
            "http://127.0.0.1:8000/p"]
    r = _wrapper(rs, "run", "--profile", "render", "--allow-host", "http://127.0.0.2:8001", "--",
                 *argv)
    assert r.returncode == EX_REFUSED, r.stderr
    assert "sets --host-resolver-rules itself" in r.stderr, r.stderr
    given = (rs.tmp / "systemd-run-argv").read_text().splitlines()
    keep = given.index("_keep")
    assert given[keep + 5] == "--"
    port, host = _proxy_port(given[keep + 6:]), _proxy_host(given[keep + 6:])
    assert host.startswith("127.") and host != "127.0.0.1", host
    assert given[keep + 6:] == hs_page.compose_render(argv, "http://127.0.0.2:8001", port, host)[0]
    (acquired,) = _of(rs, "heavy_slot_acquired")
    assert acquired["reach"] == "page-origin+allow" and _record(rs)["reach"] == "page-origin+allow"
    assert _record(rs)["proxy"]["origins"] == ["http://127.0.0.1:8000", "http://127.0.0.2:8001"]


@browser_needs_linux
def test_a_browser_through_plain_run_is_held_to_its_page(rs):
    """The hook sends a browser command typed in Bash through plain run, and it is
    held to its page there as a render is."""
    _stub(rs, "chromium", STUB_BROWSER)
    argv = ["chromium", "--headless", "--screenshot=out.png", "https://127.0.0.1:8443/"]
    r = _wrapper(rs, "run", "--", *argv)
    assert r.returncode == 0, r.stderr
    given = (rs.tmp / "browser-argv").read_text().splitlines()
    host = _proxy_host(given)
    assert host.startswith("127.") and host != "127.0.0.1", host
    assert ["chromium", *given] == hs_page.compose_render(argv, None, _proxy_port(given), host)[0]
    (acquired,) = _of(rs, "heavy_slot_acquired")
    assert acquired["reach"] == "page-origin"
    # a version read opens no page: it runs, kept to no host, with no proxy
    r = _wrapper(rs, "run", "--", "chromium", "--version")
    assert r.returncode == 0, r.stderr
    given = (rs.tmp / "browser-argv").read_text().splitlines()
    assert given[0] == "--version" and _switches(given, "--host-resolver-rules") == [PAGE_MAP]
    assert "--no-proxy-server" in given
    assert [e["reach"] for e in _of(rs, "heavy_slot_acquired")] == ["page-origin", "no-host"]


class _Reached(Exception):
    """A stub's sign that a plain run went on past the point under test."""


def _reached(*_args, **_kwargs):
    raise _Reached


@pytest.mark.parametrize("program", [
    "chromium",
    "google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
])
def test_a_plain_run_off_linux_refuses_a_browser_and_names_it(monkeypatch, capsys, program):
    """On a host that is not Linux (macOS, stubbed here), a plain run refuses a
    browser at exit 2, a version read too, naming it, before any proxy or slot."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(hs_page, "_RenderProxy", _reached)
    monkeypatch.setattr(hs_page, "slot_dir", _reached)
    name = program.rsplit("/", 1)[-1]
    for argv in ([program, "--headless", "--screenshot=out.png", "https://127.0.0.1:8443/"],
                 ["timeout", "60", program, "https://127.0.0.1:8443/"],
                 [program, "--version"]):
        assert hs_page.cmd_run(["--", *argv]) == EX_REFUSED
        err = capsys.readouterr().err
        assert err.startswith(f"heavy-slot: NOT RUN: `{name}` is a browser, and a plain run "
                              "starts a browser on Linux only"), err
        assert err.rstrip().endswith("(this host: darwin)"), err


def test_a_plain_run_on_linux_takes_a_browser_on_to_its_page_s_proxy(monkeypatch, capsys):
    """The same browser on Linux goes on to the proxy that keeps it to its page."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(hs_page, "_RenderProxy", _reached)
    with pytest.raises(_Reached):
        hs_page.cmd_run(["--", "chromium", "--headless", "--screenshot=out.png",
                         "https://127.0.0.1:8443/"])
    assert "is a browser" not in capsys.readouterr().err


def test_a_plain_run_off_linux_still_takes_a_job_that_is_not_a_browser(monkeypatch, capsys):
    """Off Linux the refusal is a browser's alone: a pytest run goes on to the slot."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(hs_page, "slot_dir", _reached)
    with pytest.raises(_Reached):
        hs_page.cmd_run(["--", "pytest", "-q"])
    assert "is a browser" not in capsys.readouterr().err


# --- what a render's processes may gain -------------------------------------------
# The keeper first sets the kernel's no_new_privs flag on itself, so nothing it
# starts gains privileges through a setuid or setgid program or a file's
# capabilities. These tests run the keeper's own code (`_keep`) as a plain child of
# the test: no systemd-run and no scope. The fixture answers the scope
# check with a cgroup path that names the unit and exists nowhere, so the keeper
# starts its job as it would in its scope, and a kill would find nothing to kill.
# Its flag can also stand in for the kernel's prctl calls.

PLAIN_KEEPER = """
import importlib.util, os, sys
script, unit, report_fd, slot_fd, flag = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("heavy_slot", script)
hs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hs)
hs._cgroup_of = lambda pid: f"/no-such-cgroup-{unit}/{unit}.scope"
if flag == "stub-kernel":  # exercise exec errors on hosts without prctl
    hs._set_no_new_privs = lambda: True
    hs._arm_parent_death = lambda sig: True
if flag == "unset":  # a kernel that cannot set the flag
    hs._set_no_new_privs = lambda: False
sys.exit(hs.cmd_keep([unit, report_fd, slot_fd, str(os.getppid()), "--", *sys.argv[6:]]))
"""
CHROMIUMS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
SANDBOX_MARK = "rendered-in-its-sandbox"


def _keep_plainly(tmp_path: Path, *argv: str, flag: str = "set", timeout: float = 60):
    """The keeper's code as a plain child (PLAIN_KEEPER), ARGV its job: its exit
    status, the job's stdout and stderr, and what the keeper reported."""
    rd, wr = os.pipe()
    slot = os.open(tmp_path / "slot-record", os.O_RDWR | os.O_CREAT, 0o600)
    unit = f"heavy-render-plain-{os.getpid()}"
    env = constructed_env(HEAVY_SLOT_DIR=tmp_path, HEAVY_SLOT_EVENTS_FILE=tmp_path / "events.jsonl",
                          PLANE_EMIT_DISABLED="1")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", PLAIN_KEEPER, str(WRAPPER), unit, str(wr), str(slot), flag,
             *argv],
            pass_fds=(wr, slot), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
    finally:
        os.close(wr)
        os.close(slot)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)  # the keeper and its job share this session
        proc.communicate()
        raise
    finally:
        with os.fdopen(rd, "rb") as fh:
            said = fh.read()
    report = {}
    for line in said.splitlines():
        report.update(json.loads(line))
    return proc.returncode, out, err, report


def _plain_run(argv: list, timeout: float) -> subprocess.CompletedProcess:
    """ARGV as a plain child in a session of its own: no keeper and no flag."""
    proc = subprocess.Popen(argv, env=constructed_env(), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _flag_already_set() -> bool:
    """Whether this test itself runs with no_new_privs set (a container can start
    every process so), when a child's flag cannot show the keeper's."""
    try:
        status = Path("/proc/self/status").read_text()
    except OSError:
        return False
    return any(line.split()[1:] == ["1"] for line in status.splitlines()
               if line.startswith("NoNewPrivs:"))


@needs_linux
def test_the_keeper_starts_its_job_with_no_new_privs(tmp_path):
    """The flag is set before the job starts, so the job and what it starts carry
    it: the job's shell runs grep, which reads its own flag as 1."""
    if _flag_already_set():
        pytest.skip("this test already runs with no_new_privs set, so a child's flag "
                    "cannot show the keeper's")
    status, out, err, report = _keep_plainly(
        tmp_path, "sh", "-c", "grep '^NoNewPrivs:' /proc/self/status; true")
    assert (status, report.get("exit")) == (0, 0), (err, report)
    assert out.split() == ["NoNewPrivs:", "1"]


def test_a_keeper_that_cannot_set_the_flag_starts_nothing(tmp_path):
    """Without the flag the keeper tells its runner why and ends at 125 with its
    job never started."""
    ran = tmp_path / "job-ran"
    status, out, err, report = _keep_plainly(tmp_path, "touch", str(ran), flag="unset")
    assert status == 125, (err, report)
    assert "no_new_privs" in report.get("error", "") and "pid" not in report, report
    assert not ran.exists()


@pytest.mark.parametrize("err", [errno.ENOEXEC, errno.ENOTDIR],
                         ids=["not-a-program", "through-a-file"])
def test_a_keeper_that_cannot_execute_its_command_reports_why(tmp_path, err):
    # The keeper's side of test_heavy_slot_run's 126 case: a file that is not a
    # program (Errno 8), a path that runs through a file (Errno 20).
    command = tmp_path / "program"
    command.write_text("invalid executable\n")
    command.chmod(0o755)
    if err == errno.ENOTDIR:
        command = command / "child"
    status, _, stderr, report = _keep_plainly(
        tmp_path, str(command), flag="set" if LINUX else "stub-kernel")
    assert report["error"] == f"{command.name}: cannot execute: {os.strerror(err)}"
    assert "pid" not in report and "exit" not in report  # no job to report as completed
    assert status == 125 and "Traceback" not in stderr


@needs_linux
def test_a_sandboxed_chromium_the_keeper_starts_still_renders(tmp_path):
    """A render's browser keeps its sandbox under the flag: a Chromium that renders
    a page with its sandbox on (no --no-sandbox) as a plain child renders it too
    when the keeper starts it. It starts a browser outside a render scope, so it
    runs only on a CI runner (GITHUB_ACTIONS set). With no Chromium there, or none
    that renders with its sandbox on even without the keeper, it skips and says why."""
    if not os.environ.get("GITHUB_ACTIONS"):
        pytest.skip("starts a browser outside a render scope, so it runs only on a CI "
                    "runner (GITHUB_ACTIONS set)")
    if _flag_already_set():
        pytest.skip("this test already runs with no_new_privs set, so a browser run "
                    "without the keeper has the flag too")
    browsers = list(dict.fromkeys(filter(None, (shutil.which(name) for name in CHROMIUMS))))
    if not browsers:
        pytest.skip(f"no Chromium on PATH ({', '.join(CHROMIUMS)})")
    why = []
    for i, browser in enumerate(browsers):
        switches = ["--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                    "--dump-dom", f"data:text/html,<p>{SANDBOX_MARK}</p>"]
        assert "--no-sandbox" not in switches
        alone = _plain_run([browser, f"--user-data-dir={tmp_path / f'alone-{i}'}", *switches],
                           timeout=120)
        if alone.returncode != 0 or SANDBOX_MARK not in alone.stdout:
            why.append(f"{browser}: {_last_line(alone.stderr) or f'exit {alone.returncode}'}")
            continue
        status, out, err, report = _keep_plainly(
            tmp_path, browser, f"--user-data-dir={tmp_path / f'keeper-{i}'}", *switches,
            timeout=120)
        assert (status, report.get("exit")) == (0, 0), (_last_line(err), report)
        assert SANDBOX_MARK in out
        return
    pytest.skip("no Chromium here renders with its sandbox on even without the keeper: "
                + "; ".join(why))


# --- the run's proxy --------------------------------------------------------------
# A page render's browser connects only through the proxy its runner starts for the
# run. Here a stub browser (a script run under the browser's name, as a browser that a
# wrapper script starts is once the wrapper has replaced itself with it) asks that
# proxy for pages, as a browser does, from page servers of the test's own. Plain run
# runs it with no scope; the render profile runs it in its scope where the host can
# make one.

STUB_PY = r"""
import json, os, signal, socket, sys, time
args = sys.argv[1:]
out = os.environ.get("STUB_OUT") or os.environ["STUB_DIR"]
said = {"argv": args, "env": sorted(os.environ), "fetched": {}, "socket_fds": None}
if os.path.isdir("/proc/self/fd"):
    fds = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink("/proc/self/fd/" + fd).startswith("socket:"):
                fds.append(fd)
        except OSError:
            pass
    said["socket_fds"] = fds
proxy = [a.split("=", 1)[1] for a in args if a.startswith("--proxy-server=")]
for url in os.environ.get("STUB_FETCH", "").split():
    host, port = proxy[-1][len("http://"):].rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=10) as s:
        s.sendall(("GET " + url + " HTTP/1.1\r\nHost: x\r\n\r\n").encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    said["fetched"][url] = data.split(b" ", 2)[1].decode() if data else "closed"


def ppid(pid):
    stat = open("/proc/%d/stat" % pid).read()
    return int(stat[stat.rindex(")") + 2:].split()[1])


kills = []
if os.environ.get("STUB_KILL_PROXY"):
    near = {os.getppid(), ppid(os.getppid())}
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                cmd = open("/proc/%s/cmdline" % name, "rb").read().split(b"\0")
                if ppid(int(name)) in near and b"_proxy" in cmd:  # the step's own word
                    kills.append(int(name))
            except OSError:
                pass
said["kills"] = kills
# Whole and in place before the kill: the runner stops this stub once its proxy ends.
note = os.path.join(out, "stub.json")
with open(note + ".part", "w") as f:
    json.dump(said, f)
os.replace(note + ".part", note)
for pid in kills:
    os.kill(pid, signal.SIGKILL)
time.sleep(float(os.environ.get("STUB_SLEEP") or 1))  # a render reads it before it ends
"""
# the stub under the browser's own name, with `extra` switches before the composed ones
LAUNCHER = '#!/bin/bash\nexec -a chromium "$STUB_CHROMIUM" -I "$STUB_DIR/stub.py" {extra} "$@"\n'


class _Page(BaseHTTPRequestHandler):
    """Answers every GET with the port it serves on, and keeps what it was sent."""

    def do_GET(self):  # noqa: N802 (the handler's own name)
        self.server.seen.append(self.path)
        body = f"port {self.server.server_address[1]}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture()
def pages():
    """Two page servers on the loopback address: a page's origin, and another port."""
    servers = []
    for _ in range(2):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
        server.daemon_threads = True
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
    yield [server.server_address[1] for server in servers], servers
    for server in servers:
        server.shutdown()
        server.server_close()


def _browser(rs, extra: str = "") -> None:
    (rs.tmp / "stub.py").write_text(STUB_PY)
    _stub(rs, "chromium", LAUNCHER.format(extra=extra))


def _plain(rs, *args, **extra) -> subprocess.CompletedProcess:
    return subprocess.run([str(WRAPPER), "run", *args],
                          env={**rs.env, **{k: str(v) for k, v in extra.items()}},
                          capture_output=True, text=True, timeout=90)


def _stub_said(rs, where: Path = None) -> dict:
    return json.loads(((where or rs.tmp) / "stub.json").read_text())


@browser_needs_linux
def test_a_render_reaches_its_page_s_origin_and_names_each_origin_it_refused(rs, pages):
    (a, b), (page, other) = pages
    _browser(rs)
    fetch = f"http://127.0.0.1:{a}/x http://127.0.0.1:{b}/ http://127.0.0.1:{b}/again"
    r = _plain(rs, "--", "chromium", "--headless", f"http://127.0.0.1:{a}/", STUB_FETCH=fetch)
    assert r.returncode == 0, r.stderr
    assert _stub_said(rs)["fetched"] == {f"http://127.0.0.1:{a}/x": "200",
                                         f"http://127.0.0.1:{b}/": "403",
                                         f"http://127.0.0.1:{b}/again": "403"}
    assert page.seen == ["/x"] and other.seen == []
    refused = [f"http://127.0.0.1:{b} (2)"]
    assert f"the render refused 1 origin(s): http://127.0.0.1:{b} (2)." in r.stderr, r.stderr
    (released,) = _of(rs, "heavy_slot_released")
    assert released["refused"] == refused
    assert (released["refused_more"], released["malformed"], released["over_cap"]) == (0, 0, 0)
    rec = _record(rs)
    assert rec["refused"] == refused and rec["reached"] == [f"http://127.0.0.1:{a} (1)"]
    assert rec["reach"] == "page-origin"
    assert rec["proxy"]["origins"] == [f"http://127.0.0.1:{a}"]


@browser_needs_linux
def test_a_render_s_browser_runs_without_the_caller_s_proxy_settings(rs, pages):
    (a, _), _ = pages
    _browser(rs)
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", http_proxy="http://192.0.2.1:3",
               HTTPS_PROXY="http://192.0.2.1:3", ALL_PROXY="socks5://192.0.2.1:3", NO_PROXY="*",
               STUB_FETCH=f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    said = _stub_said(rs)
    assert said["fetched"] == {f"http://127.0.0.1:{a}/": "200"}
    assert not [k for k in said["env"]
                if k.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")]
    if said["socket_fds"] is not None:  # where /proc says: the proxy's socket stays its own
        assert said["socket_fds"] == []


@browser_needs_linux
def test_two_renders_at_once_each_reach_only_their_own_page(rs, pages):
    (a, b), _ = pages
    (rs.state / "slots").write_text("2\n")
    _browser(rs)
    runs = []
    for mine, theirs, name in ((a, b, "one"), (b, a, "two")):
        (rs.tmp / name).mkdir()
        env = {**rs.env, "STUB_OUT": str(rs.tmp / name), "STUB_SLEEP": "1",
               "STUB_FETCH": f"http://127.0.0.1:{mine}/ http://127.0.0.1:{theirs}/"}
        runs.append((subprocess.Popen([str(WRAPPER), "run", "--", "chromium",
                                       f"http://127.0.0.1:{mine}/"], env=env,
                                      stderr=subprocess.PIPE, text=True), mine, theirs, name))
    for proc, mine, theirs, name in runs:
        err = proc.communicate(timeout=90)[1]
        assert proc.returncode == 0, err
        assert _stub_said(rs, rs.tmp / name)["fetched"] == {f"http://127.0.0.1:{mine}/": "200",
                                                            f"http://127.0.0.1:{theirs}/": "403"}
        assert f"refused 1 origin(s): http://127.0.0.1:{theirs} (1)." in err, err


@browser_needs_linux
def test_an_allow_admits_its_one_origin_and_a_bare_host_its_two(rs, pages):
    (a, b), (_, other) = pages
    _browser(rs)
    r = _plain(rs, "--allow-host", f"http://127.0.0.1:{b}", "--", "chromium",
               f"http://127.0.0.1:{a}/", STUB_FETCH=f"http://127.0.0.1:{b}/ http://127.0.0.2:{b}/")
    assert r.returncode == 0, r.stderr
    assert _stub_said(rs)["fetched"] == {f"http://127.0.0.1:{b}/": "200",
                                         f"http://127.0.0.2:{b}/": "403"}
    assert other.seen == ["/"] and "bare host" not in r.stderr
    r = _plain(rs, "--allow-host", "127.0.0.2", "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    assert "--allow-host 127.0.0.2 is a bare host, so it admits two origins" in r.stderr
    assert _record(rs)["proxy"]["origins"] == [f"http://127.0.0.1:{a}", "https://127.0.0.2:443",
                                               "http://127.0.0.2:80"]
    assert [e["reach"] for e in _of(rs, "heavy_slot_acquired")] == ["page-origin+allow"] * 2


@browser_needs_linux
@pytest.mark.parametrize("folder, name", [
    ("etc/chromium/policies/managed", "policy.json"),
    ("etc/opt/chrome/policies/managed", "any-name"),
    ("Library/Managed Preferences", "com.google.Chrome.plist"),
])
def test_a_page_render_does_not_run_beside_a_managed_browser_policy(rs, pages, folder, name):
    (a, _), _ = pages
    _browser(rs)
    where = rs.tmp / "policy-root" / folder
    where.mkdir(parents=True)
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr  # an empty folder sets nothing
    (where / name).write_text("{}")
    (rs.tmp / "stub.json").unlink()
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_REFUSED and "managed browser policy" in r.stderr, r.stderr
    assert not (rs.tmp / "stub.json").exists()
    assert _of(rs, "heavy_slot_refused") == [{"where": "page", "shape": "chromium",
                                              "why": "policy"}]
    # a version read reaches no host and has no proxy: it runs as before
    r = _plain(rs, "--", "chromium", "--version")
    assert r.returncode == 0, r.stderr


def test_a_proxy_that_never_reports_ready_is_reaped(rs, monkeypatch):
    # Stand in for the child interpreter. Keep the report pipe open until the
    # runner gives up and closes the control pipe, as a slow lookup would.
    _stub(rs, "silent-proxy", """#!/usr/bin/env python3
import os, sys
control_fd = int(sys.argv[sys.argv.index("_proxy") + 3])
os.read(control_fd, 1)
""")
    monkeypatch.setattr(sys, "executable", str(rs.tmp / "bin" / "silent-proxy"))
    monkeypatch.setattr(hs_page, "PROXY_READY_S", 0.5)  # the wait, not its length, is the case
    proxy = hs_page._RenderProxy("127.0.0.1")
    assert proxy.start() == "the render's proxy was not ready within 0.5 s"
    assert proxy.proc.returncode == 0
    assert proxy.rd is None and proxy.ctl is None


@browser_needs_linux
def test_a_render_whose_proxy_is_not_ready_is_refused_and_lets_its_slot_go(rs, pages):
    (a, _), _ = pages
    _browser(rs)
    r = _plain(rs, "--", "chromium", "http://nonexistent-host.invalid/")
    assert r.returncode == EX_REFUSED, r.stderr
    assert "nonexistent-host.invalid could not be looked up" in r.stderr
    assert _last_line(r.stderr).startswith("heavy-slot: NOT RUN"), r.stderr
    assert not (rs.tmp / "stub.json").exists() and _record(rs) == {}
    assert _of(rs, "heavy_slot_refused") == [{"where": "proxy", "shape": "chromium", "why": "host"}]
    assert not _of(rs, "heavy_slot_acquired")
    # the slot was let go: the next render takes it
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr


@needs_linux
@pytest.mark.parametrize("extra, switch", [
    ("--no-proxy-server", "--no-proxy-server"),
    ("--proxy-pac-url=http://192.0.2.9/p.pac", "--proxy-pac-url"),
    ("--proxy-auto-detect", "--proxy-auto-detect"),
    ("--proxy-server=http://192.0.2.9:3128", "--proxy-server"),
    ("--proxy-bypass-list=192.0.2.9", "--proxy-bypass-list"),
    ("--host-rules=MAP*192.0.2.9", "--host-rules"),
    ("--load-extension=/srv/192.0.2.9", "--load-extension"),
    ("--disable-extensions-except=/srv/192.0.2.9", "--disable-extensions-except"),
])
def test_a_browser_whose_own_command_line_differs_from_the_composed_one_is_stopped(
        rs, pages, extra, switch):
    """A launcher's own switches reach the browser after the runner composed it: the
    runner reads the browser's own command line and stops the render, naming the
    switch, never its value."""
    (a, _), _ = pages
    _browser(rs, extra)
    began = time.monotonic()
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", STUB_SLEEP="60")
    assert r.returncode == EX_STOPPED, r.stderr
    assert time.monotonic() - began < 30
    stop = _record(rs)["stop"]
    assert stop["line"] == "reach" and switch in stop["reading"], stop
    assert "(reach)" in r.stderr and "run STOPPED" in r.stderr, r.stderr
    assert "192.0.2.9" not in stop["reading"] and "192.0.2.9" not in r.stderr
    (stopped,) = _of(rs, "heavy_slot_stopped")
    assert stopped["line"] == "reach" and "192.0.2.9" not in json.dumps(_events(rs))


@needs_linux
def test_a_wrapper_script_is_read_once_it_has_become_the_browser(rs, pages):
    (a, _), _ = pages
    (rs.tmp / "stub.py").write_text(STUB_PY)
    _stub(rs, "chromium", '#!/bin/bash\nsleep 1\nexec -a chromium "$STUB_CHROMIUM" -I "$STUB_DIR/stub.py" '
                          '"$@"\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", STUB_SLEEP="2",
               STUB_FETCH=f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    assert "stop" not in _record(rs) and _stub_said(rs)["fetched"] == {
        f"http://127.0.0.1:{a}/": "200"}


@needs_linux
def test_a_job_that_never_becomes_a_browser_is_stopped(rs, pages):
    (a, _), _ = pages
    _stub(rs, "chromium", "#!/bin/sh\nsleep 30\n")
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {
        "line": "reach",
        "reading": "no browser command line could be read within 3 s of the job's start"}


@needs_linux
def test_a_render_whose_proxy_ends_early_is_stopped(rs, pages):
    (a, _), _ = pages
    _browser(rs)
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", STUB_KILL_PROXY="1",
               STUB_SLEEP="60")
    assert r.returncode == EX_STOPPED, r.stderr
    assert len(_stub_said(rs)["kills"]) == 1
    # What the stub did, as the runner saw it: the proxy ended while the browser ran,
    # and without the counts it sends when it is told to end.
    assert _record(rs)["stop"] == {"line": "proxy",
                                   "reading": "the run's proxy ended before its browser did"}
    assert _record(rs)["refused"] == [] and _record(rs)["malformed"] == "unknown"


@needs_linux
def test_a_render_in_its_scope_reaches_only_its_page_s_origin(rs, user_scope, pages):
    (a, b), (page, other) = pages
    _browser(rs)
    r = _render(rs, "chromium", f"http://127.0.0.1:{a}/",
                STUB_FETCH=f"http://127.0.0.1:{a}/in http://127.0.0.1:{b}/")
    assert r.returncode == 0, r.stderr
    assert page.seen == ["/in"] and other.seen == []
    (released,) = _of(rs, "heavy_slot_released")
    assert released["refused"] == [f"http://127.0.0.1:{b} (1)"] and released["ended"] == "done"


@needs_linux
def test_a_render_whose_proxy_ends_is_stopped_and_not_counted_as_a_kill(rs, user_scope, pages):
    """The proxy is the runner's: its end stops the render, and the retry rule, which
    weighs renders, does not count it."""
    (a, _), _ = pages
    _browser(rs)
    r = _render(rs, "chromium", f"http://127.0.0.1:{a}/", STUB_KILL_PROXY="1", STUB_SLEEP="60")
    assert r.returncode == EX_STOPPED, r.stderr
    rec = _record(rs)
    assert rec["ended"] == "killed" and rec["stop"]["line"] == "proxy", rec
    assert _render_record(rs) == [] and "No render starts before" not in r.stderr, r.stderr
    (stopped,) = _of(rs, "heavy_slot_stopped")
    assert stopped["line"] == "proxy" and stopped["hold"] is False
    r = _render(rs, "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr  # no retry wait follows it


@needs_linux
def test_a_render_s_browser_is_read_in_its_scope(rs, user_scope, pages):
    (a, _), _ = pages
    _browser(rs, "--no-proxy-server")
    r = _render(rs, "chromium", f"http://127.0.0.1:{a}/", STUB_SLEEP="60")
    assert r.returncode == EX_STOPPED, r.stderr
    rec = _record(rs)
    assert rec["ended"] == "killed" and rec["stop"]["line"] == "reach", rec
    assert "--no-proxy-server" in rec["stop"]["reading"]
    assert _render_record(rs) == [] and "No render starts before" not in r.stderr, r.stderr


@needs_linux
@pytest.mark.parametrize("title, switch", [
    ("/usr/lib/chromium/chromium $* --no-proxy-server", "--no-proxy-server"),
    ("/usr/lib/chromium/chromium --proxy-server=http://192.0.2.9:3128 $*", "--proxy-server"),
])
def test_a_browser_line_that_reads_as_one_spaced_word_is_still_judged(rs, pages, title, switch):
    """Chromium on Linux rewrites its process title, after which /proc gives its command
    line as one string, the words joined by spaces. The runner judges that string too:
    a switch that undoes the proxy by its word, the render's own switches by their text."""
    (a, _), _ = pages
    _stub(rs, "chromium", f'#!/bin/bash\nexec -a "{title}" cat < <(sleep 30)\n')
    began = time.monotonic()
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert time.monotonic() - began < 20
    stop = _record(rs)["stop"]
    assert stop["line"] == "reach" and switch in stop["reading"], stop
    assert "192.0.2.9" not in stop["reading"] and "192.0.2.9" not in r.stderr


@needs_linux
def test_a_spaced_line_as_composed_with_the_stock_launcher_s_empty_switches_runs(rs, pages):
    (a, _), _ = pages
    _stub(rs, "chromium", '#!/bin/bash\nmkdir -p "$STUB_DIR/real" && cp "$STUB_CHROMIUM" "$STUB_DIR/real/chromium"\n'
                          'exec -a "/usr/lib/chromium/chromium --load-extension= '
                          '--disable-extensions-except= $*" "$STUB_DIR/real/chromium" < <(sleep 2)\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    assert "stop" not in _record(rs)


@needs_linux
def test_a_process_whose_executable_is_a_browser_is_read_whatever_it_calls_itself(rs, pages):
    (a, _), _ = pages
    _stub(rs, "chromium", '#!/bin/bash\nmkdir -p "$STUB_DIR/real" && cp "$STUB_CHROMIUM" "$STUB_DIR/real/chromium"\n'
                          'exec -a "renamed --headless" "$STUB_DIR/real/chromium" < <(sleep 30)\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {"line": "reach",
                                   "reading": "the browser runs without the render's --proxy-server"}


@needs_linux
@pytest.mark.parametrize("code", [0, 3])
def test_a_job_that_ends_before_its_browser_is_read_does_not_end_done(rs, pages, code):
    """The window rule waits 3 s for a browser's line; a job that ends sooner, its browser
    never read, is stopped on the same line, not passed as done, and the reading names
    the job's own exit."""
    (a, _), _ = pages
    _stub(rs, "chromium", f"#!/bin/sh\nexit {code}\n")
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {
        "line": "reach",
        "reading": f"the job ended (exit {code}) before its browser's command line was read"}


@needs_linux
def test_the_stock_launcher_s_empty_extension_switches_do_not_stop_a_render(rs, pages):
    """Debian's chromium launcher adds --load-extension= or --disable-extensions-except=
    with an empty list when no system extension is installed: neither loads anything."""
    (a, _), _ = pages
    _browser(rs, "--load-extension= --disable-extensions-except=")
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", STUB_SLEEP="1",
               STUB_FETCH=f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    assert "stop" not in _record(rs)
    assert _stub_said(rs)["fetched"] == {f"http://127.0.0.1:{a}/": "200"}


@pytest.mark.parametrize("raw, words", [
    (b"chromium\0--headless\0http://x/\0", ["chromium", "--headless", "http://x/"]),
    (b"\0--no-proxy-server\0--headless\0", ["", "--no-proxy-server", "--headless"]),
    (b"chromium\0\0--headless\0", ["chromium", "", "--headless"]),
    (b"/usr/lib/chromium/chromium --headless\0\0\0\0", ["/usr/lib/chromium/chromium --headless"]),
    (b"", None),
    (b"\0\0\0", None),
])
def test_a_command_line_keeps_each_word_in_its_place(raw, words):
    """/proc ends a command line with a NUL, and a rewritten title may be padded with
    more: those go, and every other word keeps its place, an empty one too."""
    assert hs_page._cmdline_words(raw) == words


def test_a_browser_named_with_an_empty_word_is_judged_from_its_first_switch():
    composed = [*PROXY, PROXY_MAP]
    trip = hs_page._Tripwire(["chromium", *composed, "http://127.0.0.1:8000/p"], 0.1)
    raw = b"\0".join(w.encode() for w in ["", "--no-proxy-server", *composed]) + b"\0"
    assert trip.judge(hs_page._cmdline_words(raw)) == (
        "the browser runs with --no-proxy-server, which the render does not set")


def test_a_rewritten_title_is_read_past_a_double_dash():
    """A -- in a title may belong to a value, so the words after it are judged too; a
    command line given word by word ends its switches at its --."""
    composed = [*PROXY, PROXY_MAP]
    trip = hs_page._Tripwire(["chromium", *composed, "http://127.0.0.1:8000/p"], 0.1)
    title = " ".join(["/usr/lib/chromium/chromium", *composed, "--user-agent=a", "--", "b",
                      "--no-proxy-server"])
    assert trip.judge([title]) == (
        "the browser runs with --no-proxy-server, which the render does not set")
    assert trip.judge(["chromium", *composed, "--user-agent=a -- b", "--", "--no-proxy-server"]) is None


@needs_linux
def test_a_browser_that_calls_itself_sh_is_judged_by_its_executable(rs, pages):
    """A shell is told by its executable, so a browser started under the name sh is read
    at once, not taken for a wrapper script until the window ends."""
    (a, _), _ = pages
    _stub(rs, "chromium", '#!/bin/bash\nmkdir -p "$STUB_DIR/real" && cp "$STUB_CHROMIUM" "$STUB_DIR/real/chromium"\n'
                          'exec -a sh "$STUB_DIR/real/chromium" < <(sleep 30)\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {"line": "reach",
                                   "reading": "the browser runs without the render's --proxy-server"}


@needs_linux
def test_a_runner_s_line_does_not_count_as_its_browser_s(rs, pages):
    """timeout carries the browser's composed switches on its own command line, and is
    read as a shell is, not yet: a program behind it that is no browser leaves the
    render's browser unread, and the window rule stops the render."""
    (a, _), _ = pages
    _stub(rs, "chromium", '#!/bin/bash\nmkdir -p "$STUB_DIR/real" && cp "$STUB_CHROMIUM" "$STUB_DIR/real/renamed"\n'
                          'exec "$STUB_DIR/real/renamed" < <(sleep 8)\n')
    r = _plain(rs, "--", "timeout", "30", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {
        "line": "reach", "reading": "no browser command line could be read within 3 s of the job's start"}


@needs_linux
@pytest.mark.parametrize("switch", ["--load-extension=/x", "--disable-extensions-except=/x"])
@pytest.mark.parametrize("form", ["argv", "title"])
def test_an_extension_switch_with_a_list_stops_a_render(rs, pages, switch, form):
    """Only an empty list loads nothing: a list with a path in it stops the render, read
    word by word or from a rewritten title."""
    (a, _), _ = pages
    if form == "argv":
        _browser(rs, switch)
    else:
        _stub(rs, "chromium", '#!/bin/bash\nmkdir -p "$STUB_DIR/real" && cp "$STUB_CHROMIUM" "$STUB_DIR/real/chromium"\n'
                              f'exec -a "/usr/lib/chromium/chromium $* {switch}" "$STUB_DIR/real/chromium" '
                              '< <(sleep 30)\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/", STUB_SLEEP="30")
    assert r.returncode == EX_STOPPED, r.stderr
    name = switch.split("=")[0]
    assert _record(rs)["stop"] == {"line": "reach",
                                   "reading": f"the browser runs with {name}, which the render does not set"}


@needs_linux
def test_a_job_that_ends_before_its_browser_is_read_in_its_scope_is_stopped(rs, user_scope, pages):
    """The scope's own end rule: the keeper reports the job's exit before any browser line
    was judged, and the render stops on line reach, the reading naming that exit."""
    (a, _), _ = pages
    _stub(rs, "chromium", "#!/bin/sh\nexit 3\n")
    r = _render(rs, "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == EX_STOPPED, r.stderr
    assert _record(rs)["stop"] == {
        "line": "reach", "reading": "the job ended (exit 3) before its browser's command line was read"}


@needs_linux
def test_a_browser_whose_executable_cannot_be_read_is_told_by_its_first_word(rs, pages):
    """A process that is not dumpable hides /proc/PID/exe: the runner then goes by the
    line's first word, so a browser named so is read and the render runs."""
    (a, _), _ = pages
    _stub(rs, "chromium", '#!/bin/bash\nexec -a chromium python3 -I -c "import ctypes, time; '
                          'ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); time.sleep(4)" "$@"\n')
    r = _plain(rs, "--", "chromium", f"http://127.0.0.1:{a}/")
    assert r.returncode == 0, r.stderr
    assert "stop" not in _record(rs)


def _tcp_row(n: int, local: str, remote: str, state: str) -> str:
    def hexed(addr: str) -> str:
        ip, port = addr.rsplit(":", 1)
        return "%08X:%04X" % (int.from_bytes(socket.inet_aton(ip), sys.byteorder), int(port))
    return f"{n:4}: {hexed(local)} {hexed(remote)} {state} 00000000:00000000 00:00000000 00000000  1000 0 {n}"


def test_the_proxy_s_address_is_picked_away_from_127_0_0_1_and_from_a_listener(tmp_path, monkeypatch):
    """On Linux a page render's proxy listens on a loopback address picked for the run,
    never 127.0.0.1 and none a listening TCP socket is bound to; elsewhere on 127.0.0.1."""
    tcp = tmp_path / "tcp"
    tcp.write_text("\n".join([
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
        _tcp_row(0, "127.0.0.5:8080", "0.0.0.0:0", "0A"),
        _tcp_row(1, "127.0.0.6:8080", "127.0.0.1:5", "01")]) + "\n")
    assert hs_page._tcp_listeners(tcp.read_text()) == {"127.0.0.5"}
    picks = iter([0, 0, 0, 0, 0, 4, 0, 7, 9])  # 127.0.0.1, 127.0.0.5 (a listener's), 127.0.7.10
    monkeypatch.setattr(hs_page.secrets, "randbelow", lambda n: next(picks))
    assert hs_page._render_proxy_host(str(tcp)) == ("127.0.7.10" if LINUX else "127.0.0.1")


def test_a_page_render_is_composed_with_the_proxy_address_it_is_given():
    out = hs_page.compose_render(["chromium", "http://127.0.0.1:8000/p"], None, PORT, "127.9.8.7")[0]
    assert _switches(out, "--proxy-server") == [f"--proxy-server=http://127.9.8.7:{PORT}"]
    assert _switches(out, "--host-resolver-rules") == [PAGE_MAP + ", EXCLUDE 127.9.8.7"]


@pytest.mark.parametrize("missing", ["--proxy-bypass-list", "--host-resolver-rules"])
@pytest.mark.parametrize("form", ["argv", "title"])
def test_a_browser_line_without_one_of_the_composed_switches_stops(missing, form):
    """The proxy, its loopback rule and the host map are each composed: a browser line
    without any one of them stops, read word by word or as a rewritten title."""
    composed = [*PROXY, PROXY_MAP]
    trip = hs_page._Tripwire(["chromium", *composed, "http://127.0.0.1:8000/p"], 0.1)
    words = ["/usr/lib/chromium/chromium", *[w for w in composed if not w.startswith(missing + "=")]]
    assert trip.judge(words if form == "argv" else [" ".join(words)]) == (
        f"the browser runs without the render's {missing}")
    full = ["/usr/lib/chromium/chromium", *composed]
    assert trip.judge(full if form == "argv" else [" ".join(full)]) is None
