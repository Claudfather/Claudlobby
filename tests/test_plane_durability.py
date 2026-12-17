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


def test_recovery_requires_coverage_and_a_sustained_return_below_the_ceiling():
    second = 10**9
    high, low = proof.CEILING + 1, proof.CEILING
    data = {"wal": [(0, high), (second, high), (2 * second, low), (11 * second, low)],
            "samples": [(second, 2), (2 * second, -1)]}
    assert proof._recovered(data, second)
    assert not proof._recovered(data, None)
    for wal in ([], [(second, low)], [(12 * second, low)], data["wal"] + [(12 * second, high)]):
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


@pytest.mark.parametrize("missing", [False, True])
def test_real_client_log_against_independent_read_only_comparator(tmp_path, monkeypatch, missing):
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

    args = SimpleNamespace(no_reader=True, release_after=0, seconds=4, kill_after=2)
    rate = {"achieved_hz": 50, "seconds": 1}
    data = {"wal": [(0, 100)], "samples": [(i * 20_000_000, 1) for i in range(50)]}
    assert proof._score(args, constructed_env(), db, witness, 2, data, rate, False, None) == int(missing)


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
    work = result.stdout.split("work dir ", 1)[1].split(" ===", 1)[0]
    assert not Path(work).exists()
