#!/usr/bin/env python3
"""Rehearse Plane daemon death on Linux (#1693, #1905).

Run with the prepared checkout's .venv/bin/python. CLAUDLOBBY_ROOT, if
supplied, must name that checkout. The data root is always new and private.
Default holds a deliberate read snapshot throughout. Compare --no-reader
(sampled WAL must stay at or below 4 MiB) or --release-after 10 to measure
recovery. WAL observations are nominally 1 Hz, with gaps over 2s refused.

Exit 0 for checks passed, 1 for failure, 2 for prerequisites, 3 for isolation
refusal. One synthetic client, one event per commit. SIGKILL exercises daemon
death only. The OS page cache survives, so this cannot test power loss.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from itertools import pairwise
import json
import os
from pathlib import Path
import re
import runpy
import signal
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import time

HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parent
PYTHON = [sys.executable, "-EsB"]
HZ = 50
CEILING = 4 * 1024 * 1024  # #1693's independent acceptance criterion
MAX_WAL_GAP_NS = 2_000_000_000  # two periods of the sampler's 1 Hz WAL clock


class IsolationError(Exception):
    pass


def _check_paths(root, db, sock):
    directory = root / "state" / "plane"
    if (root.resolve() != root or db != db.resolve() or sock != sock.resolve()
            or db != directory / "plane.db" or sock != directory / "ingest.sock"
            or db.exists() or sock.exists()):
        raise IsolationError("expected fresh database and socket under the private root")


def _check_child(child, root, info, schema):
    if (child.poll() is not None or info.get("pid") != child.pid or info.get("root") != str(root)
            or info.get("schema_state") != "read" or info.get("sql_schema") != schema):
        raise IsolationError("probe does not identify our child, private root and initialized schema")
    argv = Path(f"/proc/{child.pid}/cmdline").read_bytes()
    if argv != b"\0".join(map(os.fsencode, child.args)) + b"\0":
        raise IsolationError("daemon command line changed")


@contextmanager
def _daemon(cli, env, root, sock):
    from claudlobby.plane.daemon import probe_daemon_info
    from claudlobby.plane.migrations import SCHEMA_USER_VERSION

    with subprocess.Popen([*cli, "serve"], cwd=CHECKOUT, env=env) as child:
        try:
            deadline = time.monotonic() + 20
            while child.poll() is None and time.monotonic() < deadline:
                info = probe_daemon_info(sock, timeout=0.5)
                if info is not None:
                    _check_child(child, root, info, SCHEMA_USER_VERSION)
                    yield child
                    return
                time.sleep(0.05)
            raise TimeoutError("daemon did not answer a readiness probe")
        finally:
            # Cleanup never searches for a pid by name or reads one from disk.
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()


def _doctor(cli, env, wal):
    size = wal.stat().st_size
    result = subprocess.run([*cli, "doctor", "--json"], cwd=CHECKOUT, env=env,
                            text=True, capture_output=True, timeout=15)
    report = json.loads(result.stdout)
    rung, = [row for row in report["data"]["rungs"] if row["name"] == "wal"]
    print(f"  doctor read {size} bytes, wal {rung['status']} — {rung['detail']}")
    pids = {int(pid) for pid in re.findall(r"\bpid (\d+)[:,]", rung["detail"])}
    return (size > CEILING and result.returncode == 4 and report["data"]["status"] == "attention"
            and rung["status"] == "attention" and pids == {os.getpid()})


def _soak(args, child, cli, env, db, sock, witness):
    from claudlobby.plane.db import connect_ro

    batches = runpy.run_path(str(HERE / "plane-durability-driver.py"))["batches"]
    sample = runpy.run_path(str(HERE / "plane-canary-sampler.py"))["sample"]
    wal = Path(f"{db}-wal")
    doctor = released = None
    doctor_at = max(1, args.release_after - 5 if args.release_after else args.seconds - 10)
    kill_at = max(1, args.seconds - 3)
    stop = Event()

    # The harness holds the snapshot. A separate plane doctor must name this
    # pid, never its own pid or the daemon's. Keep the connection on release.
    with (nullcontext() if args.no_reader else closing(connect_ro(db))) as reader, \
            ThreadPoolExecutor(max_workers=2) as pool:
        if reader is not None:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()
            print(f"  reader pid {os.getpid()} holding snapshot")
        else:
            print("  no reader held (attribution control)")

        start_ns = time.monotonic_ns()
        sampling = pool.submit(sample, child.pid, wal, args.seconds + 1, HZ, stop)
        try:
            # Keep sending even after reaching the minimum. Kill on a fresh
            # acknowledgment late in the soak, never on a timer alone.
            with closing(batches(sock, witness, max(2, args.seconds))) as traffic:
                for count, verdict in enumerate(traffic, 1):
                    if verdict != "ok":
                        raise RuntimeError(f"expected accepted traffic, got {verdict} at batch {count}")
                    if sampling.done():
                        sampling.result()
                        raise RuntimeError("sampler ended before the kill")
                    elapsed = (time.monotonic_ns() - start_ns) / 1e9
                    if (reader is not None and doctor is None and elapsed >= doctor_at
                            and wal.stat().st_size > CEILING):
                        doctor = pool.submit(_doctor, cli, env, wal)
                    if args.release_after and released is None and elapsed >= args.release_after:
                        if doctor is None or not doctor.done():
                            raise RuntimeError("doctor did not finish while the reader held its snapshot")
                        reader.commit()
                        released = time.monotonic_ns()
                    if (elapsed >= kill_at and count >= args.kill_after
                            and (reader is None or (doctor is not None and doctor.done()))):
                        stop.set()
                        child.kill()
                        kill_ns = time.monotonic_ns()
                        if child.wait(timeout=5) != -signal.SIGKILL:
                            raise RuntimeError("daemon death by SIGKILL unconfirmed")
                        print(f"  SIGKILL after {count} acknowledged events")
                        break
                else:
                    raise RuntimeError("missing late acknowledgment or held-reader observation")
        finally:
            stop.set()
        data, rate = sampling.result()
        # A stalled sampler can truncate both streams at the same instant.
        # Only the controller knows how long traffic actually ran.
        data.update(start_ns=start_ns, kill_ns=kill_ns)
        named = doctor is not None and doctor.result()
    return count, data, rate, named, released


def _runs(samples):
    """Maximal completed runs of the same syscall. Exclude time on CPU (-1)."""
    start, current = samples[0]
    for stamp, number in samples[1:]:
        if number != current:
            if current >= 0:
                yield start, (stamp - start) / 1e6
            start, current = stamp, number


def _service(samples, rate, requested):
    print(f"  achieved rate {rate['achieved_hz']:.1f} Hz over {rate['seconds']:.2f}s"
          f" ({len(samples)} samples)")
    if (rate["achieved_hz"] < HZ / 2 or len(samples) < requested * HZ / 2
            or not any(number >= 0 for _, number in samples)):
        return False
    busy = sorted(ms for _, ms in _runs(samples) if ms >= 50)
    p95 = busy[int(len(busy) * 0.95)] if busy else 0
    print(f"  busy runs {len(busy)} (>=50ms), p95 {p95:.0f} ms, max {max(busy, default=0):.0f} ms")
    return True


def _wal_covered(data, start=None):
    """High aggregate syscall throughput cannot fill a hole in the WAL series."""
    calls, wal = data["samples"], data["wal"]
    if not calls or any(type(t) is not int or t < 0 or type(size) is not int or size < 0
                        for t, size in wal):
        return False
    if start is None:
        start = data["start_ns"]
    end = data["kill_ns"]
    stamps = [t for t, _ in wal if t >= start]
    return (len(stamps) >= 2 and stamps[0] - start <= MAX_WAL_GAP_NS
            and all(0 < b - a <= MAX_WAL_GAP_NS for a, b in pairwise(stamps))
            and stamps[-1] <= calls[-1][0] <= end
            and end - stamps[-1] <= MAX_WAL_GAP_NS)


def _recovered(data, released):
    if released is None or not _wal_covered(data, released):
        return False
    after = [(t, size) for t, size in data["wal"] if t >= released]
    for i, (stamp, size) in enumerate(after):
        if size <= CEILING:
            back = (stamp - released) / 1e9
            peak = max(value for _, value in after[i:])
            longest = max((ms for t, ms in _runs(data["samples"]) if released <= t <= released + 10e9),
                          default=0)
            print(f"  after release {back:.1f}s to recover, max since {peak} bytes,"
                  f" longest busy run in first 10s {longest:.0f} ms")
            return back <= 10 and peak <= CEILING and after[-1][0] >= released + 10e9
    return False


def _score(args, env, db, witness, count, data, rate, named, released):
    samples = witness.with_name("samples.json")
    samples.write_text(json.dumps(data))
    # Independent process, read-only ledger. Inject one missing acknowledged
    # id at the comparator on every run, without altering SQLite or the log.
    result = subprocess.run([*PYTHON, HERE / "plane-canary-compare.py", "--db", db,
                             "--witness", witness, "--samples", samples], cwd=CHECKOUT,
                            env=env, text=True, capture_output=True, check=True, timeout=30)
    verdict = json.loads(result.stdout)
    print(result.stdout.strip())
    checks = []

    def check(ok, label):
        checks.append(ok)
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")

    check(verdict["comparator_fires"] is True, f"Check 1 detector: {verdict['comparator_detail']}")
    check(verdict["acked"] == count >= args.kill_after and verdict["lost"] == 0,
          f"Check 1: {verdict['acked']} acknowledged, {verdict['lost']} absent from the ledger")
    measured = verdict["wal_readable"] and _wal_covered(data)
    if args.no_reader:
        check(measured and verdict["wal_max"] <= CEILING,
              "Check 2: no-reader WAL sampled at or below 4 MiB with no gaps over 2s")
    else:
        check(measured, "Check 2: WAL sampled with no gaps over 2s")
        check(named, "Check 2 (#1905): doctor flags the WAL over 4 MiB and names only the held reader")
    if args.release_after:
        check(_recovered(data, released), "Check 2b: WAL back under the ceiling within 10s and stays under")
    print("  Check 3: daemon death only. No evidence about power loss or host death.")
    check(_service(data["samples"], rate, max(1, args.seconds - 3)),
          f"Check 4: readable syscall samples at half the requested {HZ} Hz or better")
    print(f"PASS={checks.count(True)} FAIL={checks.count(False)}")
    return 0 if all(checks) else 1


def _run(args, work):
    from claudlobby.plane.daemon import socket_path
    from claudlobby.plane.db import db_file
    from tests.plane_setup import initialize_plane

    root = work / "root"
    root.mkdir(mode=0o700)
    db = db_file(root)
    sock = socket_path(root)
    witness = work / "witness.log"
    _check_paths(root, db, sock)
    if initialize_plane(root) != db:
        raise IsolationError("initialized database differs from the expected path")
    env = {"HOME": str(work), "TMPDIR": str(work), "PATH": os.defpath, "LANG": "C.UTF-8",
           "CLAUDLOBBY_ROOT": str(root), "PLANE_SOCKET": str(sock), "PLANE_EMIT_DISABLED": "1"}
    cli = [*PYTHON, "-m", "claudlobby", "--root", str(root), "plane"]
    print(f"=== #1693 Plane durability: {CHECKOUT}, work dir {work} ===", flush=True)
    with _daemon(cli, env, root, sock) as child:
        print(f"  isolation: verified private daemon pid {child.pid}, root and schema")
        measurements = _soak(args, child, cli, env, db, sock, witness)
    return _score(args, env, db, witness, *measurements)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--kill-after", type=int, default=40, help="minimum acknowledgments before late kill")
    parser.add_argument("--no-reader", action="store_true")
    parser.add_argument("--release-after", type=int, default=0, help="seconds to hold the snapshot (0 = whole soak)")
    args = parser.parse_args(argv)
    if args.seconds < 1 or args.kill_after < 1:
        parser.error("--seconds and --kill-after must be positive")
    if args.release_after and (args.no_reader or not 6 <= args.release_after <= args.seconds - 15):
        parser.error("--release-after needs a held reader, at least 6s, and 15s of soak after it")
    if sys.platform != "linux":
        parser.error("Linux only (/proc sampling)")

    if Path(os.environ.get("CLAUDLOBBY_ROOT", CHECKOUT)).resolve() != CHECKOUT:
        parser.error("CLAUDLOBBY_ROOT must name the checkout under test")
    sys.path.insert(0, str(CHECKOUT))
    import claudlobby
    if Path(claudlobby.__file__).resolve() != CHECKOUT / "claudlobby/__init__.py":
        parser.error("interpreter imports a different checkout")
    try:
        with tempfile.TemporaryDirectory(prefix="plane-proof-", dir="/tmp") as work:
            return _run(args, Path(work).resolve())
    except IsolationError as exc:
        print(f"REFUSING: {exc}", file=sys.stderr)
        return 3
    except (ImportError, sqlite3.Error, TimeoutError) as exc:
        parser.error(str(exc))
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    def _interrupt(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _interrupt)
    signal.signal(signal.SIGHUP, _interrupt)
    sys.exit(main())
