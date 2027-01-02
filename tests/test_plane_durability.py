"""The #1693 instrument must refuse bad evidence, including pending receipts."""

from contextlib import closing
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
from threading import Event

import pytest

from claudlobby.plane import daemon
from claudlobby.plane.emit_api import emit_batch
from harness import rehearse_plane_durability as proof
from tests.conftest import constructed_env
from tests.plane_setup import initialize_plane


DRIVER = runpy.run_path(str(proof.HERE / "plane-durability-driver.py"))


@pytest.mark.parametrize("result,expected", [
    ({"event_id": "a", "status": "committed"}, "ok"),
    ({"event_id": "a", "status": "duplicate"}, "ok"),
    ({"event_id": "a", "status": "spooled"}, "spooled"),
    ({"event_id": "other", "status": "committed"}, "error"),
    ({"event_id": "a", "status": "unknown"}, "error"),
    (None, "error"),
])
def test_receipts_require_matching_recorded_outcomes(result, expected):
    receipt = DRIVER["receipt"]
    assert receipt({"ok": True, "results": [result]}, ["a"]) == expected
    assert receipt({"ok": True, "results": [result]}, ["a", "b"]) == "error"
    assert receipt({"ok": False, "results": [result]}, ["a"]) == "refused"


def test_private_paths_reject_existing_or_redirected_storage(tmp_path):
    root = tmp_path.resolve()
    db, sock = root / "state/plane/plane.db", root / "state/plane/ingest.sock"
    proof._check_paths(root, db, sock)
    db.parent.mkdir(parents=True)
    db.touch()
    with pytest.raises(proof.IsolationError):
        proof._check_paths(root, db, sock)
    db.unlink()
    sock.symlink_to(root / "unrelated")
    with pytest.raises(proof.IsolationError):
        proof._check_paths(root, db, sock)


def test_readiness_requires_matching_probe_and_exact_argv(tmp_path, monkeypatch):
    args = ["python", "-m", "claudlobby", "--root", str(tmp_path), "plane", "serve"]
    child = SimpleNamespace(pid=123, args=args, poll=lambda: None)
    info = dict(pid=123, root=str(tmp_path), schema_state="read", sql_schema=7)
    argv = b"\0".join(os.fsencode(arg) for arg in args) + b"\0"
    monkeypatch.setattr(Path, "read_bytes", lambda self: argv)
    proof._check_child(child, tmp_path, info, 7)
    for wrong in [dict(pid=1234), dict(root=str(tmp_path.parent)), dict(sql_schema=6),
                  dict(schema_state="unavailable")]:
        with pytest.raises(proof.IsolationError):
            proof._check_child(child, tmp_path, {**info, **wrong}, 7)
    argv = argv.replace(os.fsencode(tmp_path), os.fsencode(tmp_path / "other"))
    with pytest.raises(proof.IsolationError):
        proof._check_child(child, tmp_path, info, 7)


def test_doctor_must_name_the_actual_reader_and_no_daemon(tmp_path, monkeypatch):
    wal = tmp_path / "wal"
    with wal.open("wb") as f:
        f.truncate(proof.CEILING + 1)
    rung = {"name": "wal", "status": "attention", "detail": f"pid {os.getpid()}, up 8s"}
    data = {"status": "attention", "rungs": [rung]}
    monkeypatch.setattr(proof.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 4, json.dumps({"data": data})))
    assert proof._doctor([], {}, wal)
    for detail in (f"pid {os.getpid()}0:", "unknown reader", f"pid {os.getpid()}: reader; pid 0: daemon"):
        rung["detail"] = detail
        assert not proof._doctor([], {}, wal)


@pytest.mark.parametrize("observations,expected", [
    pytest.param(range(1, 14), True, id="one-second-cadence"),
    pytest.param(range(3, 14, 2), True, id="two-second-gaps"),
    pytest.param([1, 2, 11], False, id="nine-second-gap"),
    pytest.param(range(4, 14), False, id="missing-start"),
    pytest.param(range(1, 11), False, id="truncated-before-deadline"),
    pytest.param([*range(1, 10), 13], False, id="gap-near-end"),
    pytest.param([*range(1, 8), 6, *range(8, 14)], False, id="clock-regression"),
    pytest.param([], False, id="missing"),
])
def test_recovery_requires_wal_coverage(observations, expected):
    second = 10**9
    data = {"start_ns": 0, "kill_ns": 13 * second,
            "wal": [(0, proof.CEILING + 1), *((t * second, 0) for t in observations)],
            "samples": [(t * 20_000_000, 1) for t in range(651)]}
    assert proof._recovered(data, second) is expected


@pytest.mark.parametrize("first,last", [(0, 13), (4, 18)])
def test_sampler_cannot_shorten_its_own_observation_window(first, last):
    second = 10**9
    data = {"start_ns": 0, "kill_ns": 18 * second,
            "samples": [(t * 20_000_000, 1) for t in range(first * 50, last * 50 + 1)],
            "wal": [(t * second, 0) for t in range(first, last + 1)]}
    assert not proof._wal_covered(data)
    if first == 0:
        assert not proof._recovered(data, second)


def test_recovery_requires_a_sustained_return_below_the_ceiling():
    second = 10**9
    high = proof.CEILING + 1
    data = {"start_ns": 0, "kill_ns": 13 * second,
            "wal": [(t * second, high if t < 11 else proof.CEILING) for t in range(14)],
            "samples": [(t * 20_000_000, 1) for t in range(651)]}
    assert proof._recovered(data, second)  # Exactly ten seconds to recover.
    assert not proof._recovered(data, None)
    # The low sample at t=11 covers the ten-second deadline, then WAL
    # sampling stops for three more seconds of the syscall observation.
    assert not proof._recovered({**data, "kill_ns": 16 * second,
                                 "samples": [(0, 1), (16 * second, 2)]}, second)
    for index, size in [(13, high), (11, high), (12, -1)]:
        wal = data["wal"].copy()
        wal[index] = (index * second, size)
        assert not proof._recovered({**data, "wal": wal}, second)


def test_starved_truncated_and_unreadable_samples_cannot_pass():
    rate = {"achieved_hz": 50, "seconds": 1}
    calls = [(i * 20_000_000, i // 4) for i in range(50)]
    assert proof._service(calls, rate, 1)
    assert not proof._service(calls, {**rate, "achieved_hz": 24.99}, 1)
    assert not proof._service(calls[:5], rate, 1)
    assert not proof._service([(t, -1) for t, _ in calls], rate, 1)
    assert list(proof._runs(calls))[0] == (0, 80)


def test_sampler_distinguishes_on_cpu_from_invalid_syscalls_and_unreadable_wal(monkeypatch):
    sample = runpy.run_path(str(proof.HERE / "plane-canary-sampler.py"))["sample"]
    monkeypatch.setitem(sample.__globals__, "open", lambda path: StringIO("malformed\n"))
    with pytest.raises(ValueError):
        sample(123, "wal", 1, 50, Event())

    def denied(path):
        raise PermissionError("unreadable WAL")

    monkeypatch.setitem(sample.__globals__, "open", lambda path: StringIO("running\n"))
    monkeypatch.setattr(os.path, "getsize", denied)
    with pytest.raises(PermissionError, match="unreadable WAL"):
        sample(123, "wal", 1, 50, Event())


@pytest.mark.parametrize("missing,sizes,expected", [
    pytest.param(False, [0, proof.CEILING, 0], 0, id="bounded-control"),
    pytest.param(True, [0, 100, 0], 1, id="missing-id"),
    pytest.param(False, [0, proof.CEILING + 1, 0], 1, id="no-reader-over-ceiling"),
    pytest.param(False, [-1, 100, 0], 1, id="invalid-size"),
    pytest.param(False, [0], 1, id="initial-sample-only"),
    pytest.param(False, [0, 0, 0], 0, id="zero-wal"),
])
def test_real_client_log_against_independent_read_only_comparator(tmp_path, monkeypatch, missing, sizes, expected):
    db = initialize_plane(tmp_path)
    witness = tmp_path / "witness"
    ids = []

    def send(_sock, events, *, timeout):
        # Report one additional acknowledgment without committing it to
        # exercise the instrument's own failure exit and identity reporting.
        event, = events
        eid = event["event_id"]
        if not (missing and ids):
            outcome, = emit_batch(tmp_path, events)
            assert outcome.status == "committed" and outcome.event_id == eid
        ids.append(eid)
        return {"ok": True, "results": [{"event_id": eid, "status": "committed"}]}

    monkeypatch.setattr(daemon, "send_batch", send)
    with closing(DRIVER["batches"]("unused", witness, 10)) as traffic:
        for _ in range(2):
            assert next(traffic) == "ok"
            assert [line.split()[1] for line in witness.read_text().splitlines()] == ids

    args = SimpleNamespace(no_reader=True, release_after=0, seconds=6, kill_after=2)
    rate = {"achieved_hz": 50, "seconds": 3}
    data = {"start_ns": 0, "kill_ns": 3 * 10**9,
            "wal": [(t * 10**9, size) for t, size in enumerate(sizes)],
            "samples": [(i * 20_000_000, 1) for i in range(150)]}
    assert proof._score(args, constructed_env(), db, witness, 2, data, rate, False, None) == expected


@pytest.mark.parametrize("argv", [
    ["--kill-after", "0"], ["--release-after", "5"], ["--release-after", "6", "--no-reader"],
    ["--release-after", "6", "--seconds", "20"],
])
def test_invalid_controls_refused_before_startup(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        proof.main(argv)
    assert exc.value.code == 2 and "Linux only" not in capsys.readouterr().err


@pytest.mark.harness
@pytest.mark.parametrize("arm", ["release", "no-reader"])
def test_plane_daemon_death(tmp_path, arm):
    """Real Linux probe, held-reader attribution, release, abrupt death and recovery."""
    controls = ["--seconds", "21", "--release-after", "6"] if arm == "release" else [
        "--seconds", "5", "--no-reader"]
    result = subprocess.run(
        [sys.executable, proof.__file__, *controls],
        cwd=tmp_path, env=constructed_env(CLAUDLOBBY_ROOT=proof.CHECKOUT, PLANE_SOCKET=tmp_path / "wrong"),
        text=True, capture_output=True, timeout=100,
    )
    if sys.platform != "linux":
        assert result.returncode == 2 and "Linux only" in result.stderr
        return
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "SIGKILL after" in result.stdout
    assert "No evidence about power loss" in result.stdout
    verdict, = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert verdict["acked"] >= 40 and verdict["comparator_fires"] and verdict["lost"] == 0
    assert verdict["wal_readable"] and verdict["wal_max"] is not None
    if arm == "release":
        assert "PASS  Check 2 (#1905)" in result.stdout and "PASS  Check 2b" in result.stdout
        assert verdict["wal_max"] > proof.CEILING
    else:
        assert "no reader held" in result.stdout
        assert 0 <= verdict["wal_min"] <= verdict["wal_max"] <= proof.CEILING
        assert "PASS  Check 2: no-reader" in result.stdout
    work = result.stdout.split("work dir ", 1)[1].split(" ===", 1)[0]
    assert not Path(work).exists()
