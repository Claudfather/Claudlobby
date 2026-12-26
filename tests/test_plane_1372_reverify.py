"""PR-#1372 RE-VERIFICATION residuals, pinned (numbered per the re-verify)."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.ingest_listener import short_socket_dir

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"


def _client(*extra, stdin='{"events": [{"event_type": "x"}]}', timeout=20):
    return subprocess.run(
        ["python3", "-S", "-E", str(LIB / "plane-socket-client.py"), *extra],
        input=stdin, capture_output=True, text=True, timeout=timeout,
    )


def test_timeout_inf_and_zero_are_usage_refusals(tmp_path):
    for bad in ("inf", "nan", "0", "-3", "99999"):
        r = _client("--socket", "/nonexistent", "--finalize-to",
                    str(tmp_path / "f"), "--timeout", bad)
        assert r.returncode == 2, (bad, r.returncode, r.stderr)
        assert "finite positive" in r.stderr, bad


def test_finalize_only_mints_and_skips_the_socket(tmp_path):
    fin = tmp_path / "fin"
    r = _client("--socket", "/nonexistent", "--finalize-to", str(fin),
                "--finalize-only",
                stdin=json.dumps({"events": [{"event_type": "task",
                                              "emitter": "t", "fleet": "f",
                                              "payload": {}}]}))
    assert r.returncode == 5
    batch = json.loads(fin.read_text())
    assert batch["events"][0]["event_id"].startswith("ev_")


def test_probe_daemon_survives_list_reply_and_trickle(tmp_path):
    """Re-verify F15 residuals: a listener replying `[]` crashed doctor on
    AttributeError; a trickle listener exceeded the requested timeout."""
    import socket as s
    import threading

    from claudlobby.plane.daemon import probe_daemon

    d = short_socket_dir("rp")

    def serve(path, behavior):
        srv = s.socket(s.AF_UNIX, s.SOCK_STREAM)
        srv.bind(str(path))
        srv.listen(1)
        srv.settimeout(6)

        def run():
            try:
                c, _ = srv.accept()
                behavior(c)
                c.close()
            except OSError:
                pass
            finally:
                srv.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    lst = d / "list"
    serve(lst, lambda c: c.sendall(b"[]\n"))
    assert probe_daemon(lst) is False, "a JSON list is not the daemon shape"

    def trickle(c):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                c.sendall(b"x")
            except OSError:
                return
            time.sleep(0.2)

    tr = d / "trickle"
    serve(tr, trickle)
    t0 = time.monotonic()
    assert probe_daemon(tr, timeout=1.0) is False
    assert time.monotonic() - t0 < 3, "trickle must not outlive the deadline"
    import shutil
    shutil.rmtree(d, ignore_errors=True)


def test_bench_negative_shim_is_a_usage_error():
    r = subprocess.run(
        [sys.executable, str(LIB.parents[1] / "bin" / "plane-bench.py"),
         "--shim", "-1"],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 2
    assert "0 or a positive integer" in r.stderr


def test_wedge_cooldown_marker_short_circuits_the_socket(tmp_path, *, scratch_plane_env):
    """Re-verify F5 blocking residual: doors emit twice, so the per-emission
    deadline compounded. A fresh wedge marker sends the SECOND emission
    straight to the raw staged queue with disclosure. The socket itself shows
    whether anybody connected, so a slow machine changes nothing."""
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    mark = root / "state" / "plane" / ".socket-wedged"
    path = scratch_plane_env.socket_dir() / "s"
    env = {"PATH": "/usr/bin:/bin", **scratch_plane_env(root, socket=path)}

    def emit(armed_at):
        mark.write_text(str(armed_at))
        return subprocess.run(
            ["bash", str(LIB / "plane-emit.sh")],
            input='{"events": [{"event_type": "task", "emitter": "t",'
                  ' "fleet": "f", "payload": {}}]}',
            capture_output=True, text=True, timeout=30, env=env)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        server.listen(4)
        server.setblocking(False)  # a connection waits to be accepted, also after its client has gone
        r = emit(int(time.time()))
        assert r.returncode == 6, r.stderr
        assert "wedge cooldown" in r.stderr
        assert list((root / "state/plane/staged").glob("*.batch"))
        with pytest.raises(BlockingIOError):
            server.accept()
        # The control: with an expired marker the same socket is connected to.
        r = emit(int(time.time()) - 3600)
        assert r.returncode == 6, r.stderr
        server.accept()[0].close()


def test_expired_wedge_marker_retries_socket_then_rearms_on_miss(tmp_path, *, scratch_plane_env):
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    mark = root / "state" / "plane" / ".socket-wedged"
    stale = int(time.time()) - 3600
    mark.write_text(str(stale))
    r = subprocess.run(
        ["bash", str(LIB / "plane-emit.sh")],
        input='{"events": [{"event_type": "task", "emitter": "t",'
              ' "fleet": "f", "payload": {}}]}',
        capture_output=True, text=True, timeout=30,
        env={"PATH": "/usr/bin:/bin", **scratch_plane_env(root),

             },
    )
    assert r.returncode == 6, r.stderr
    assert "wedge cooldown" not in r.stderr, "expired marker must not gate"
    assert int(mark.read_text()) > stale, "the missed retry re-arms a fresh cooldown"
    assert list((root / "state/plane/staged").glob("*.batch"))
