"""The ingest daemon (Phase-2 T0): socket protocol, taxonomy mirror, spool
drain, lifecycle events, single-instance + stale-socket recovery.

Socket paths live under a SHORT tmp dir, never pytest's tmp_path: macOS caps
sun_path at 104 bytes and pytest's tmp factory routinely exceeds it. The db
root stays on tmp_path (no length limit there).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import sqlite3
import threading
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from claudlobby.plane import PLANE_SCHEMA_VERSION
from claudlobby.plane.daemon import (
    DAEMON_LOG_NAME,
    DaemonAlreadyRunning,
    MAX_REQUEST_BYTES,
    MAX_SOCKET_PATH_BYTES,
    PlaneDaemon,
    SocketOverrideInvalid,
    SocketPathTooLong,
    _check_sun_path,
    send_batch,
)
from claudlobby.plane.db import connect, db_file, db_path
from claudlobby.plane.ids import ensure_host_uid, mint_event_id
from claudlobby.plane.schema_state import PendingMigrationError
from tests.conftest import constructed_env
from tests.ingest_listener import short_socket_dir
from tests.plane_setup import initialize_plane
from claudlobby.plane.spool import spool_dir, spool_write


def _short_sock_dir() -> Path:
    return short_socket_dir("pd")


def _comm(suffix="2", body="over the wire") -> dict:
    return {
        "event_type": "communication",
        "emitter": "daemon-test",
        "fleet": "example-fleet",
        "payload": {
            "msg_id": "msg_" + suffix * 32,
            "sender": "bot:example-fleet/alpha",
            "message_class": "notice",
            "body": body,
            "privacy": "full",
        },
    }


@pytest.fixture()
def running(tmp_path: Path, scratch_plane_env):
    """A live daemon on a short socket; yields (root, sock_path, daemon).
    Capture is armed FULL so round-trip content is assertable — and its being
    honored at all is itself the transport-never-changes-semantics check
    (an unarmed root drops bodies at the door exactly like the CLI)."""
    initialize_plane(tmp_path)
    cap = tmp_path / "state" / "plane"
    cap.mkdir(parents=True, exist_ok=True)
    (cap / "capture.json").write_text('{"*": "full"}')
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    for _ in range(200):
        if sock.exists():
            break
        time.sleep(0.02)
    else:
        raise AssertionError("daemon never bound its socket")
    yield tmp_path, sock, daemon
    daemon.stop()
    t.join(timeout=10)
    assert not t.is_alive(), "daemon did not stop"


def test_commit_roundtrip_and_row_lands(running):
    root, sock, _ = running
    resp = send_batch(sock, [_comm()])
    assert resp["ok"] is True
    assert resp["results"][0]["status"] == "committed"
    eid = resp["results"][0]["event_id"]
    conn = connect(db_path(root))
    row = conn.execute(
        "SELECT body, schema_version FROM communications WHERE event_id = ?",
        (eid,),
    ).fetchone()
    conn.close()
    assert row["body"] == "over the wire"
    assert row["schema_version"] == PLANE_SCHEMA_VERSION


def test_replay_same_event_id_is_duplicate(running):
    root, sock, _ = running
    eid = mint_event_id()
    req = {**_comm("3"), "event_id": eid}
    assert send_batch(sock, [req])["results"][0]["status"] == "committed"
    again = send_batch(sock, [req])
    assert again["ok"] is True
    assert again["results"][0]["status"] == "duplicate"


def test_contract_violation_mirrors_exit_2_and_writes_nothing(running):
    root, sock, _ = running
    bad = _comm("4")
    bad["payload"]["message_class"] = "yell"
    resp = send_batch(sock, [bad])
    assert resp["ok"] is False and resp["code"] == "contract_violation"
    conn = connect(db_path(root))
    n = conn.execute(
        "SELECT COUNT(*) FROM communications WHERE msg_id = ?",
        ("msg_" + "4" * 32,),
    ).fetchone()[0]
    conn.close()
    assert n == 0


def test_malformed_and_empty_requests_are_bad_request(running):
    root, sock, daemon = running
    for payload in (b"not json\n", b"\n", b'{"nope": 1}\n', b'{"events": []}\n',
                    b'{"events": [42]}\n'):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        client.connect(str(sock))
        client.sendall(payload)
        try:
            client.shutdown(socket.SHUT_WR)
        except OSError:
            pass  # daemon already replied+closed — the race send_batch guards too
        buf = b""
        while b"\n" not in buf:
            chunk = client.recv(65536)
            if not chunk:
                break
            buf += chunk
        client.close()
        resp = json.loads(buf)
        assert resp["ok"] is False and resp["code"] == "bad_request", payload
        if payload == b"\n":
            from claudlobby.plane.migrations import SCHEMA_USER_VERSION
            assert resp["serving"] == daemon.serving_info()
            assert resp["serving"]["root"] == str(root.resolve())
            assert resp["serving"]["sql_schema"] == SCHEMA_USER_VERSION


def test_oversize_request_refused_not_fatal(running):
    _, sock, _ = running
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(30)
    client.connect(str(sock))
    blob = b"x" * (MAX_REQUEST_BYTES + 2)
    try:
        client.sendall(blob)
        client.shutdown(socket.SHUT_WR)  # macOS: ENOTCONN once the daemon has closed (#2215)
    except OSError:
        pass  # daemon may reset mid-send after refusing; either way it answered/closed
    try:
        buf = client.recv(65536)
        if buf:
            assert json.loads(buf)["code"] == "bad_request"
    except OSError:
        pass
    client.close()
    # the daemon survived: a normal request still round-trips
    assert send_batch(sock, [_comm("5")])["ok"] is True


def test_slow_client_does_not_kill_the_daemon(running):
    _, sock, _ = running
    lingerer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    lingerer.connect(str(sock))
    lingerer.sendall(b'{"events"')  # never finishes, never newlines
    # don't wait the full 30s read timeout — just prove interleaving works:
    # the daemon is serial per connection, so close the lingerer and verify
    # the next request is served.
    lingerer.close()
    assert send_batch(sock, [_comm("6")])["ok"] is True


def test_a_slow_checkpoint_does_not_delay_the_reply(running, monkeypatch):
    """#1693: every wedge arm measured on 2026-09-26 was the checkpoint cadence
    running INSIDE a request, before the reply. The caller must be released,
    reply written AND connection closed, before the cadence runs.

    Deterministic, not timed: the cadence below blocks until the test has seen
    both. A daemon that still runs it first cannot answer at all, so this fails
    on its own socket deadline rather than on a latency threshold.
    """
    _, sock, daemon = running
    entered, release = threading.Event(), threading.Event()
    real_after_batch = daemon.writer.after_batch

    def a_slow_checkpoint():
        entered.set()
        release.wait(timeout=30)
        real_after_batch()

    monkeypatch.setattr(daemon.writer, "after_batch", a_slow_checkpoint)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5.0)
    try:
        client.connect(str(sock))
        client.sendall(json.dumps({"events": [_comm("7")]}).encode() + b"\n")
        buf = b""
        try:
            while not buf.endswith(b"\n"):
                chunk = client.recv(65536)
                assert chunk, "the daemon closed the connection without replying"
                buf += chunk
            reply = json.loads(buf)
            # End of stream too, not just the reply line: a caller that reads
            # to EOF must not wait on the checkpoint either.
            eof = client.recv(65536)
        except socket.timeout:
            pytest.fail("no reply and close within 5s: the caller waited on the checkpoint")
        assert reply["ok"] is True and reply["results"][0]["status"] == "committed"
        assert eof == b"", "the daemon held the connection open"
        assert not release.is_set()
        # Positive control: deleting the cadence would pass everything above.
        # It must still run, after the caller has gone.
        assert entered.wait(timeout=5), "the checkpoint cadence never ran"
    finally:
        release.set()
        client.close()


def test_stale_socket_is_recovered(tmp_path: Path):
    initialize_plane(tmp_path)
    sdir = _short_sock_dir()
    sock = sdir / "s"
    dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    dead.bind(str(sock))
    dead.close()               # bound then closed: path exists, nobody listens
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                if send_batch(sock, [_comm("7")])["ok"]:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("daemon never recovered the stale socket")
    finally:
        daemon.stop()
        t.join(timeout=10)
        shutil.rmtree(sdir, ignore_errors=True)


def test_second_daemon_refuses_while_first_lives(running):
    root, sock, _ = running
    second = PlaneDaemon(root, socket_override=sock)
    with pytest.raises(DaemonAlreadyRunning):
        second.serve(install_signals=False)


def test_sun_path_guard_refuses_long_paths():
    with pytest.raises(SocketPathTooLong):
        _check_sun_path(Path("/" + "x" * 120 + "/s"))


def test_deep_root_whose_public_path_fits_still_binds(tmp_path: Path):
    """Regression: the hidden rename-in name must not push a public path
    that FITS sun_path over the limit — macOS TMPDIR roots did exactly
    that (public 94 bytes, verbose tmp suffix ~120)."""
    initialize_plane(tmp_path)
    base = _short_sock_dir()
    deep = base / ("d" * (86 - len(f"{base}/") - len("/s")))
    deep.mkdir()
    sock = deep / "s"
    assert len(str(sock).encode()) == 86 <= MAX_SOCKET_PATH_BYTES
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not sock.exists():
            time.sleep(0.05)
        assert sock.exists(), "public-fits root must bind"
    finally:
        daemon.stop()
        t.join(timeout=10)
        shutil.rmtree(base, ignore_errors=True)


def test_drain_on_start_ingests_preexisting_spool(tmp_path: Path, *, scratch_plane_env):
    initialize_plane(tmp_path)
    eid = mint_event_id()
    fin = {**_comm("8"), "event_id": eid,
           "occurred_at": "2026-08-24T00:00:00+00:00",
           "schema_version": PLANE_SCHEMA_VERSION}
    spool_write(tmp_path, [fin], "db was down")
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    try:
        # WAIT ON THE THING ASSERTED. This polled until the spool file
        # disappeared, which is the CLAIM: the daemon takes the entry out of
        # the spool and commits its rows afterwards, so those are two events
        # and not one. On a machine slow enough to separate them the read
        # landed in between and the test failed HONESTLY -- the daemon was
        # right and the predicate did not cover the assertion. CI never
        # separated them, which is why it looked environment-specific and was
        # not.
        #
        # The ceiling is deliberately unchanged. Widening the wait would have
        # turned a correct failure into a slow pass and put back exactly the
        # by-feel poll bound #1602 removed; what moved is the PREDICATE, which
        # is now the assertion itself. A daemon that claims and never commits
        # still fails this test, and fails it at the same 10s.
        # The fixture already applied the schema; only a committed row proves
        # the daemon completed its startup drain.
        # Poll the committed row, not the earlier disappearance of the claimed
        # spool file. A transient SQLite error is "not yet"; the assertion is
        # still required at the deadline.
        deadline = time.time() + 10
        n = drained = 0
        while True:
            try:
                conn = connect(db_path(tmp_path))
                try:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM communications WHERE event_id = ?",
                        (eid,),
                    ).fetchone()[0]
                    # The REASON, not just the event name. Both the startup
                    # drain and the interval drain emit
                    # `spool_drain_completed`, so counting the event proves a
                    # drain happened and not WHICH -- and this test is named
                    # for the startup one. Measured: with the startup drain
                    # deleted outright this test still passed, because
                    # `_last_drain` starts at 0.0 and `time.monotonic()` is
                    # uptime-scale, so the first loop pass satisfies ANY
                    # interval (9999s included) and the interval drain does
                    # the work instead. A test that passes with its own
                    # subject removed is not testing its subject.
                    drained = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE kind='system'"
                        " AND event='spool_drain_completed'"
                        " AND json_extract(detail, '$.reason') = 'startup'"
                    ).fetchone()[0]
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                n = drained = 0          # no db, or no schema yet
            if (n, drained) == (1, 1) or time.time() >= deadline:
                break
            time.sleep(0.05)
        assert n == 1, "startup drain must ingest the stranded entry"
        assert drained == 1, "a drain that did work emits its system event"
    finally:
        daemon.stop()
        t.join(timeout=10)
        assert not t.is_alive(), "daemon did not stop"


def test_lifecycle_events_recorded(tmp_path: Path, *, scratch_plane_env):
    initialize_plane(tmp_path)
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    for _ in range(200):
        if sock.exists():
            break
        time.sleep(0.02)
    daemon.stop()
    t.join(timeout=10)
    assert not t.is_alive(), "daemon did not stop"
    conn = connect(db_path(tmp_path))
    events = [r[0] for r in conn.execute(
        "SELECT event FROM events WHERE kind='system' ORDER BY ingest_seq"
    )]
    host = ensure_host_uid(tmp_path / "state")
    subj = conn.execute(
        "SELECT subject_kind, subject_uid FROM events WHERE event='daemon_started'"
    ).fetchone()
    conn.close()
    assert "daemon_started" in events and "daemon_stopping" in events
    assert (subj["subject_kind"], subj["subject_uid"]) == ("host", host)


def test_opted_out_root_drops_body_with_proof_triple(tmp_path: Path, *, scratch_plane_env):
    """Transport never changes semantics: the daemon path applies the SAME
    capture policy the CLI applies. Proven on the STRIPPING side, which is the
    half with a mechanism to get wrong — an explicit `{"*": "metadata"}` opt-out
    drops the body at the door and retains the proof triple. (The default side
    is `test_unconfigured_root_keeps_the_body_through_the_daemon` below; since
    2026-09-20 the shipped default is `full`, so an unconfigured root no longer
    exercises the stripper at all.)"""
    initialize_plane(tmp_path)
    (tmp_path / "state" / "plane").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "plane" / "capture.json").write_text('{"*": "metadata"}')
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    for _ in range(200):
        if sock.exists():
            break
        time.sleep(0.02)
    try:
        resp = send_batch(sock, [_comm("a", body="secret content")])
        assert resp["ok"] is True
        conn = connect(db_path(tmp_path))
        row = conn.execute(
            "SELECT body, body_sha256, body_bytes, privacy FROM communications"
        ).fetchone()
        conn.close()
        assert row["body"] is None and row["privacy"] == "metadata"
        assert row["body_sha256"] and row["body_bytes"] > 0
    finally:
        daemon.stop()
        t.join(timeout=10)
        assert not t.is_alive(), "daemon did not stop"


def test_unconfigured_root_keeps_the_body_through_the_daemon(tmp_path: Path, *, scratch_plane_env):
    """The other half of the same property: with no capture.json the daemon
    stores the body, exactly as the CLI does under the shipped default."""
    initialize_plane(tmp_path)
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    for _ in range(200):
        if sock.exists():
            break
        time.sleep(0.02)
    try:
        resp = send_batch(sock, [_comm("a", body="secret content")])
        assert resp["ok"] is True
        conn = connect(db_path(tmp_path))
        row = conn.execute("SELECT body, privacy FROM communications").fetchone()
        conn.close()
        assert row["privacy"] == "full" and row["body"] == "secret content"
    finally:
        daemon.stop()
        t.join(timeout=10)
        assert not t.is_alive(), "daemon did not stop"


def test_socket_file_mode_is_0600(running):
    _, sock, _ = running
    import stat

    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600


def test_two_daemons_racing_one_socket_yield_exactly_one_server(tmp_path: Path):
    """PR-#1345 review F2 (+ own pre-probe): the old probe→unlink→bind was a
    TOCTOU window — two racers both bound, last rename owned the path, the
    loser's shutdown deleted the winner's socket. The lifetime flock makes
    the race deterministic: one serves, one refuses."""
    sdir = _short_sock_dir()
    sock = sdir / "s"
    r2 = tmp_path / "other-root"
    r2.mkdir()
    initialize_plane(tmp_path)
    initialize_plane(r2)
    d1 = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    d2 = PlaneDaemon(r2, socket_override=sock, drain_interval=9999)
    outcomes: dict[str, str] = {}

    def run(name, d):
        try:
            d.serve(install_signals=False)
            outcomes[name] = "served"
        except DaemonAlreadyRunning:
            outcomes[name] = "refused"

    t1 = threading.Thread(target=run, args=("d1", d1), daemon=True)
    t2 = threading.Thread(target=run, args=("d2", d2), daemon=True)
    t1.start(); t2.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and len(outcomes) < 1:
            time.sleep(0.05)
        assert list(outcomes.values()) == ["refused"], (
            f"exactly one racer must refuse immediately: {outcomes}")
        # the winner serves — and its socket answers
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                if send_batch(sock, [_comm("b")])["ok"] is not None:
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise AssertionError("the surviving daemon never answered")
    finally:
        d1.stop(); d2.stop()
        t1.join(timeout=10); t2.join(timeout=10)
        shutil.rmtree(sdir, ignore_errors=True)
    assert sorted(outcomes.values()) == ["refused", "served"]


def test_shutdown_never_unlinks_a_replaced_socket(running):
    """F2's nastier half: if the public path is no longer OUR inode, leaving
    is someone else's file — shutdown must not delete it."""
    root, sock, daemon = running
    os.unlink(sock)
    sock.write_text("imposter")           # somebody else's file at our path
    daemon.stop()
    for _ in range(200):                   # lock release marks the finally done
        if daemon._lock_fd is None:
            break
        time.sleep(0.05)
    assert daemon._lock_fd is None, "daemon never finished shutting down"
    assert sock.exists() and sock.read_text() == "imposter", (
        "shutdown deleted a file it does not own")


def test_a_socket_replaced_as_it_is_published_is_never_taken_for_ours(
    tmp_path: Path, monkeypatch
):
    """The daemon must learn which inode is its socket BEFORE it publishes it.
    Read back from the public path after the rename, the identity is whatever
    sits there at that instant: a replacement landing between the rename and
    the read was recorded as the daemon's own and deleted at shutdown. That is
    how test_shutdown_never_unlinks_a_replaced_socket flaked in CI, since its
    fixture yields as soon as the path exists. Here the replacement lands
    inside the publish itself, so the window is hit every time."""
    initialize_plane(tmp_path)
    sdir = _short_sock_dir()
    sock = sdir / "s"
    real_replace = os.replace

    def replace_then_swap(src, dst, *args, **kwargs):
        real_replace(src, dst, *args, **kwargs)
        if Path(dst) == sock:          # the publish: someone else takes the path
            os.unlink(sock)
            sock.write_text("imposter")

    monkeypatch.setattr(os, "replace", replace_then_swap)
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    try:
        for _ in range(200):
            if daemon._sock_stat is not None:
                break
            time.sleep(0.02)
        assert daemon._sock_stat is not None, "daemon never published its socket"
        daemon.stop()
        t.join(timeout=10)
        assert daemon._lock_fd is None, "daemon never finished shutting down"
        assert sock.exists() and sock.read_text() == "imposter", (
            "shutdown deleted a file it does not own")
    finally:
        daemon.stop()
        t.join(timeout=10)
        shutil.rmtree(sdir, ignore_errors=True)


def test_override_parent_is_never_chmodded(tmp_path: Path):
    """PR-#1345 review F7: --socket must not mutate an operator directory."""
    initialize_plane(tmp_path)
    sdir = _short_sock_dir()
    os.chmod(sdir, 0o755)
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(
        target=lambda: daemon.serve(install_signals=False), daemon=True
    )
    t.start()
    try:
        for _ in range(200):
            if sock.exists():
                break
            time.sleep(0.02)
        import stat as _stat

        assert _stat.S_IMODE(os.stat(sdir).st_mode) == 0o755, (
            "the daemon chmodded a directory it does not own")
    finally:
        daemon.stop()
        t.join(timeout=10)
        shutil.rmtree(sdir, ignore_errors=True)


def test_missing_override_parent_refuses(tmp_path: Path):
    from claudlobby.plane.daemon import SocketOverrideInvalid

    daemon = PlaneDaemon(
        tmp_path, socket_override=Path("/tmp/claude/nope-nope/s"),
        drain_interval=9999,
    )
    with pytest.raises(SocketOverrideInvalid):
        daemon.serve(install_signals=False)


def test_failed_drain_advances_the_deadline(tmp_path: Path, monkeypatch):
    """PR-#1345 review F9: a broken db retried once per accept tick (~1s)
    forever; the deadline now advances at ATTEMPT."""
    initialize_plane(tmp_path)
    from claudlobby.plane import daemon as daemon_mod

    calls = []

    def broken_drain(root, conn, host_uid):
        calls.append(1)
        raise RuntimeError("db is broken")

    monkeypatch.setattr(daemon_mod, "drain", broken_drain)
    d = PlaneDaemon(tmp_path, drain_interval=600)
    assert d._last_drain == 0.0
    d._drain_spool(reason="probe")
    assert len(calls) == 1
    assert d._last_drain > 0.0, "a FAILED attempt must still stamp the deadline"
    stamped = d._last_drain
    if time.monotonic() - stamped < 600:
        pass  # within interval: the serve loop's guard would not re-fire
    d._drain_spool(reason="probe2")   # direct call still runs (loop guards)
    assert len(calls) == 2


def _emit_via_shim(env):
    shim = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "plane-emit.sh"
    batch = json.dumps({"events": [_comm("f", body="via the shim")]})
    return subprocess.run(["bash", str(shim)], input=batch, capture_output=True, text=True,
                          env=constructed_env(**env), timeout=20)


def test_shim_end_to_end_through_real_daemon(running, *, scratch_plane_env):
    """claudlobby/_runtime_scripts/plane-emit.sh -> claudlobby/_runtime_scripts/plane-socket-client.py -> daemon -> row: the
    whole rung-1 chain, cross-language, on a real db."""
    root, sock, _ = running
    r = _emit_via_shim(scratch_plane_env(root, socket=sock))
    assert r.returncode == 0, r.stderr
    eid = r.stdout.strip().splitlines()[0]
    conn = connect(db_path(root))
    row = conn.execute(
        "SELECT body FROM communications WHERE event_id = ?", (eid,)
    ).fetchone()
    conn.close()
    assert row is not None and row["body"] == "via the shim"


@pytest.mark.parametrize("deadline", [None, "6"], ids=["default", "extended"])
def test_door_deadline_with_stalled_daemon(running, scratch_plane_env, monkeypatch, deadline):
    """#1693. Delay the real daemon from accept, independent of client startup time."""
    root, sock, daemon = running
    handle = daemon._handle
    done = threading.Event()

    def stalled(conn):
        time.sleep(1.5)
        result = handle(conn)
        done.set()
        return result

    monkeypatch.setattr(daemon, "_handle", stalled)
    env = scratch_plane_env(root, socket=sock)
    env.update(PLANE_EMIT_CLASS="door", FLEET_NAME="example-fleet", BOT_ID="alpha")
    if deadline:
        env["PLANE_SOCKET_DEADLINE_DOOR_S"] = deadline
    reply = _emit_via_shim(env)
    plane = root / "state/plane"
    arms = plane / ".socket-arms"
    assert (plane / ".socket-wedged").exists() == (deadline is None)
    if deadline is None:
        assert reply.returncode == 6 and "batch STAGED" in reply.stderr, reply.stderr
        row, = arms.read_text().splitlines()
        _, kind, seconds, _, who, cause = row.split("\t")
        assert (kind, seconds, who, cause) == ("door", "1.0", "bot:example-fleet/alpha", "timeout")
    else:
        assert reply.returncode == 0, reply.stderr
        assert "batch STAGED" not in reply.stderr and "wedge cooldown" not in reply.stderr
        assert not arms.exists()
    assert done.wait(10)
    with sqlite3.connect(db_path(root)) as conn:
        assert conn.execute("SELECT body FROM communications").fetchall() == [("via the shim",)]


def _doctor(root: Path):
    import subprocess
    import sys as _sys

    return subprocess.run(
        [_sys.executable, "-m", "claudlobby", "--root", str(root),
         "plane", "doctor"],
        capture_output=True, text=True,
    )


def test_doctor_daemon_rung_serving_and_never_armed(running, tmp_path: Path):
    """T9: three-state daemon rung. A live daemon reads serving; an
    initialized root that never started one needs attention (S5a-02)."""
    root, sock, _ = running
    import claudlobby.plane.daemon as dmod

    # The daemon BINDS (daemon.py:541) before it emits `daemon_started`
    # (:561), and `_await_bind` waits only for the socket FILE — so this rung's
    # input may not exist yet when the socket does. Pre-existing window; #1693's
    # synchronous=FULL widened it from microseconds to reliably losable (~40% of
    # runs) by adding an fsync to that emit. Wait for the FACT the assertion
    # depends on rather than for a proxy that precedes it.
    _await_daemon_started(root)

    # the doctor probes the DEFAULT socket path; point the check at ours by
    # exercising the never-armed branch on a fresh root and the serving branch
    # via the daemon's own root only when the default path matches — here the
    # override socket means the default path is absent, so this root reads the
    # STARTED-NOT-SERVING attention branch instead (daemon_started was logged).
    r = _doctor(root)
    assert r.returncode == 4  # Common CLI conflict/attention result.
    assert "not serving" in r.stdout and "stage input for daemon replay" in r.stdout
    assert "pending, not committed" in r.stdout
    from claudlobby.plane.emit_api import emit

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    initialize_plane(fresh)
    emit(fresh, {"event_type": "work_item", "emitter": "t9",
                 "fleet": "f", "payload": {
                     "work_item_id": "wi_" + "9" * 32, "title": "t",
                     "created_by": "bot:f/a", "workstream_id": "ws-test"}})
    # An initialized plane with no daemon records no hook or timer emit, so
    # "never armed" is ATTENTION, and so is anything staged meanwhile (S5a-02).
    r2 = _doctor(fresh)
    assert r2.returncode == 4, r2.stdout
    assert "[ATTENTION] daemon — never armed" in r2.stdout and "NOT recorded" in r2.stdout
    assert "[ok] staged depth — 0 pending" in r2.stdout
    (fresh / "state/plane/staged").mkdir(exist_ok=True)
    (fresh / "state/plane/staged/1-ev_x.batch").write_text('{"events": []}\n')
    r3 = _doctor(fresh)
    assert "[ATTENTION] staged depth — 1 pending" in r3.stdout, r3.stdout
    assert "only a serving plane daemon replays this queue" in r3.stdout


def test_send_batch_raises_oserror_when_no_daemon(tmp_path: Path):
    sdir = _short_sock_dir()
    try:
        with pytest.raises(OSError):
            send_batch(sdir / "absent", [_comm("9")])
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


def test_the_probe_state_names_what_one_probe_saw(running):
    """#2086: the boolean probe read a listener that missed its deadline as no
    daemon, and two readers then said ingest was down. The state probe keeps
    what it saw: the daemon's own answer, a listener that did not answer in
    time, no socket file, a socket file nothing listens on, a path longer than
    the daemon binds, and an answer that is not the daemon's."""
    import claudlobby.plane.daemon as dmod
    from tests.ingest_listener import listening_socket
    _root, sock, _daemon = running
    assert dmod.probe_daemon_state(sock) == "serving" and dmod.probe_daemon(sock)
    sdir = _short_sock_dir()
    try:
        assert dmod.probe_daemon_state(sdir / "absent", 0.2) == "down"
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(str(sdir / "dead"))   # a socket file left by a listener that is gone
        dead.close()
        assert dmod.probe_daemon_state(sdir / "dead", 0.2) == "down"
        assert dmod.probe_daemon_state(sdir / ("x" * MAX_SOCKET_PATH_BYTES), 0.2) == "down"
        with listening_socket(sdir / "slow", answer=None) as slow:
            started = time.monotonic()
            assert dmod.probe_daemon_state(slow, 0.2) == "unanswered"
            assert time.monotonic() - started >= 0.2   # it waited out its deadline
            assert not dmod.probe_daemon(slow, 0.2)
        with listening_socket(sdir / "other", answer=b"[]\n") as other:
            assert dmod.probe_daemon_state(other, 0.2) == "invalid"
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


# =============================================================================
# #1485 — the stale-daemon exit. REAL PROCESSES for the exit itself,
# deliberately: the whole defect is a long-lived process holding modules the
# install has since replaced, and an in-thread daemon shares this
# interpreter's modules, so it can model the refusal but never the RELAUNCH
# the fix depends on.
#
# Every real-process pin here must FAIL FAST rather than hang. `wait()` on a
# PIPEd child can deadlock on a full pipe buffer, and `communicate()` with no
# timeout against a daemon that is alive-but-unbound blocks the suite
# forever — a pin that cannot fail is not a pin. Hence _reap/_await_bind/
# _wait_exit below: bounded, and they print the daemon's stderr when they
# give up.
# =============================================================================

def _serve_proc(root: Path, sock: Path):
    return subprocess.Popen(
        [sys.executable, "-m", "claudlobby", "--root", str(root),
         "plane", "serve", "--socket", str(sock), "--drain-interval", "9999"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _reap(proc, timeout: float = 20.0) -> tuple[str, str]:
    """Stop the daemon and drain its pipes — always bounded, and callable
    twice (a helper may reap on the way to pytest.fail, and the test's own
    finally reaps again; a second communicate() on closed pipes raises)."""
    cached = getattr(proc, "_reaped", None)
    if cached is not None:
        return cached
    if proc.poll() is None:
        proc.terminate()
        try:
            proc._reaped = proc.communicate(timeout=timeout)
            return proc._reaped
        except subprocess.TimeoutExpired:
            proc.kill()
    try:
        proc._reaped = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:  # pragma: no cover — kill() was ignored
        proc.kill()
        proc._reaped = ("", "")
    return proc._reaped


def _await_daemon_started(root: Path, timeout: float = 30.0) -> None:
    """Block until the `daemon_started` row is READABLE in the plane.

    Not the same event as the socket appearing: the daemon binds first and
    records afterwards, so a test that reads this rung right after the bind is
    racing the record. Polls the db the doctor rung itself reads, so the wait
    ends on exactly the condition the assertion needs.
    """
    import sqlite3

    from claudlobby.plane.db import db_file
    deadline = time.monotonic() + timeout
    db = db_file(root)
    while time.monotonic() < deadline:
        if db.exists():
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM events WHERE event='daemon_started'"
                    ).fetchone()
                finally:
                    conn.close()
                if row and row[0]:
                    return
            except sqlite3.Error:
                pass                      # mid-write; try again
        time.sleep(0.05)
    raise AssertionError(
        f"daemon_started never became readable in {timeout}s — the rung under "
        "test has no input, so a verdict here would be about the wait, not the rung"
    )


def _await_bind(proc, sock: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock.exists() or proc.poll() is not None:
            break
        time.sleep(0.05)
    if not sock.exists():
        _out, err = _reap(proc)
        pytest.fail(f"daemon never bound (rc={proc.returncode}) within"
                    f" {timeout}s:\n{err}")


def _wait_exit(proc, timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _out, err = _reap(proc)
        pytest.fail(f"daemon still running after {timeout}s:\n{err}")
    proc._reaped = (out, err)   # so the caller's finally-_reap is a no-op
    return proc.returncode, out, err


def _bump_user_version(root: Path, version: int) -> None:
    """The live shape: a NEWER package migrated this db in place (on the Mini
    it was `plane doctor` running migration 0010), and the daemon's loaded
    code supports less than what it now finds."""
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(str(db_path(root)))
    try:
        conn.execute(f"PRAGMA user_version = {version}")
    finally:
        conn.close()


def _read_user_version(root: Path) -> int:
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(str(db_file(root)))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


NEWER = 999   # unreachable by any real migration; never needs bumping


def test_daemon_exits_when_the_db_outruns_it_mid_life(tmp_path: Path):
    """The Mini's exact sequence: daemon up and healthy, a migration lands
    under it, the next emit finds the db newer than the loaded code. The
    daemon must ANSWER the refusal (so the shim can name the condition) and
    then EXIT, so its supervisor relaunches it on the current install."""
    initialize_plane(tmp_path)
    sdir = _short_sock_dir()
    sock = sdir / "s"
    proc = _serve_proc(tmp_path, sock)
    try:
        _await_bind(proc, sock)

        # READINESS IS A COMPLETED ROUND TRIP, not a bound socket, and this
        # line is the whole fix for a race that failed 5/5 here and 2/3 in CI.
        # _await_bind returns when the socket appears, but the daemon still has
        # startup work after that: it checks the schema and emits daemon_started.
        # A version bump landing inside that window makes the daemon refuse at
        # STARTUP and exit before it ever accepts this connection — so the
        # client sees ConnectionResetError instead of the typed refusal, and
        # the test silently becomes a duplicate of its own sibling,
        # test_daemon_starting_up_stale_exits_and_leaves_no_socket.
        #
        # Measured, not reasoned: without this, 0 of 5 runs reached the reply;
        # with it, 6 of 6. Gating on the migrated user_version is NOT enough —
        # it is observable at 3 and 9 mid-migration, and the race survived it.
        # Only a reply proves the serve loop is live, which is the property
        # `mid_life` in this test name actually means.
        assert send_batch(sock, [_comm("b", body="readiness")])["ok"] is True

        _bump_user_version(tmp_path, NEWER)

        reply = send_batch(sock, [_comm("a", body="after the migration")])
        assert reply.get("ok") is False
        assert reply.get("code") == "downgrade", reply

        rc, _out, err = _wait_exit(proc)
        assert rc != 0, "a stale daemon that exits 0 reads as a clean stop"
        assert rc == 4, f"exit {rc}: the taxonomy's downgrade code is 4"
        assert "exiting so the supervisor relaunches me" in err, err
        assert f"user_version={NEWER}" in err, err
        # ONE line about it — a relaunch loop must not spam the journal — and
        # it says "supports <=N" ONCE (the fold: the wrapper used to append a
        # clause the DowngradeError message already carried).
        said = [ln for ln in err.splitlines() if "relaunches me" in ln]
        assert len(said) == 1, said
        assert said[0].count("supports <=") == 1, said[0]
        # It names where the loop is visible, because nothing else records it:
        # a process refusing the db cannot write a row about refusing the db.
        assert DAEMON_LOG_NAME in said[0], said[0]
        # ...and no doomed stopping receipt underneath it.
        assert "lifecycle emit failed (daemon_stopping)" not in err, err
        assert not sock.exists(), "the exiting daemon left its socket behind"
    finally:
        _reap(proc)
        shutil.rmtree(sdir, ignore_errors=True)


def test_daemon_starting_up_stale_exits_and_leaves_no_socket(tmp_path: Path):
    """The relaunch's own next lap, and the un-updated-install case.

    The check runs immediately AFTER bind rather than before it (the fold:
    before bind it ran migrate() on paths that never serve, which is how a
    refused serve migrated the live plane). So the socket exists for the
    bind-to-check window and is unlinked on the way out — what a door must
    never meet is a daemon SITTING there refusing everything, and that is
    what is pinned: past the exit there is no socket, so every door gets a
    plain ENOENT and goes cold."""
    initialize_plane(tmp_path)
    _bump_user_version(tmp_path, NEWER)

    sdir = _short_sock_dir()
    sock = sdir / "s"
    started = time.monotonic()
    proc = _serve_proc(tmp_path, sock)
    try:
        rc, _out, err = _wait_exit(proc)
        elapsed = time.monotonic() - started
        assert rc == 4, f"exit {rc}: {err}"
        assert "exiting so the supervisor relaunches me" in err, err
        assert not sock.exists(), "the exiting daemon left its socket behind"
        # The bound is generous on purpose (a cold `python -m claudlobby`
        # import dominates it); what it pins is that the check runs at
        # STARTUP rather than waiting for traffic that may never come.
        assert elapsed < 30
    finally:
        _reap(proc)
        shutil.rmtree(sdir, ignore_errors=True)


def test_a_supported_db_still_serves(tmp_path: Path):
    """The positive control the two negatives need: the startup check must
    not be a daemon that refuses to start. Same rig, unbumped db."""
    initialize_plane(tmp_path)
    sdir = _short_sock_dir()
    sock = sdir / "s"
    proc = _serve_proc(tmp_path, sock)
    try:
        _await_bind(proc, sock)
        reply = send_batch(sock, [_comm("b", body="healthy")])
        assert reply.get("ok") is True, reply
        assert proc.poll() is None, "the daemon exited on a supported db"
    finally:
        _reap(proc)
        shutil.rmtree(sdir, ignore_errors=True)


# -- the fold: a REFUSED serve must never create or migrate the db -----------
# In-process on purpose (no subprocess): the claim is about what the startup
# check TOUCHES, and every refusal below happens inside _bind().

def test_a_serve_refused_for_its_socket_parent_never_creates_the_db(tmp_path: Path):
    """The startup check used to run migrate() BEFORE _bind(), so a serve
    refused for a bad --socket parent still created and MIGRATED the plane on
    its way out (reproduced). That is #1485's own trigger: a serve invoked
    from a newer checkout against the live root is exactly how the running
    daemon becomes the stale one — and 0010 holds a seconds-long write lock
    while doing it, outside the daemon lock."""
    sdir = _short_sock_dir()          # sun_path is checked before the parent
    try:
        d = PlaneDaemon(tmp_path, socket_override=sdir / "nope" / "s")
        with pytest.raises(SocketOverrideInvalid):
            d.serve(install_signals=False)
        assert not db_file(tmp_path).exists(), "a refused serve created the plane"
        assert not (tmp_path / "state").exists(), (
            "a refused serve provisioned state/ — db_file is a pure join and"
            " the check must leave nothing behind"
        )
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


def test_a_serve_refused_by_the_lock_leaves_the_db_version_alone(tmp_path: Path):
    """The refusal shape that bites a LIVE host: a second serve against a root
    whose daemon is already up. It must not migrate the db the running daemon
    is serving — doing so is precisely what makes the running daemon stale."""
    # An UNMIGRATED db, deliberately: version 0 is the one stamp migrate()
    # would certainly move, so "still 0" is unambiguous evidence that the
    # refused serve never wrote. (A hand-stamped older version is not: the
    # migration would fail on the already-present tables and leave the number
    # alone for a reason that has nothing to do with this fix.)
    connect(db_path(tmp_path)).close()
    assert _read_user_version(tmp_path) == 0

    sdir = _short_sock_dir()
    sock = sdir / "s"
    # Hold the lifetime lock the way a live daemon does. flock is per open
    # file description, so a second open in THIS process conflicts too.
    fd = os.open(sock.with_name(sock.name + ".lock"),
                 os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        d = PlaneDaemon(tmp_path, socket_override=sock)
        with pytest.raises(DaemonAlreadyRunning):
            d.serve(install_signals=False)
        assert _read_user_version(tmp_path) == 0, (
            "a serve refused by the lock migrated the live db anyway"
        )
    finally:
        os.close(fd)
        shutil.rmtree(sdir, ignore_errors=True)


def test_a_root_whose_state_is_a_regular_file_refuses_before_lifecycle(tmp_path: Path):
    """An unreadable storage root cannot pass explicit startup admission."""
    state = tmp_path / "state"
    content = "this is a regular file, not a directory\n"
    state.write_text(content)
    sdir = _short_sock_dir()
    sock = sdir / "s"
    try:
        daemon = PlaneDaemon(tmp_path, socket_override=sock)
        with pytest.raises(sqlite3.OperationalError):
            daemon.serve(install_signals=False)
        assert not sock.exists()
        assert state.read_text() == content
        assert list(tmp_path.iterdir()) == [state]
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


@pytest.mark.parametrize("schema_version", [None, 1], ids=["absent", "old"])
def test_startup_requires_explicit_apply_before_identity_or_queue_replay(tmp_path, schema_version):
    if schema_version is not None:
        initialize_plane(tmp_path, schema_version=schema_version)
    staged = tmp_path / "state/plane/staged"
    _stage(staged, "queued.batch", [_comm("9")])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    sdir = _short_sock_dir()
    sock = sdir / "s"
    try:
        daemon = PlaneDaemon(tmp_path, socket_override=sock)
        with pytest.raises(PendingMigrationError, match="no command migrates|only the first managed set-up or a backup restore"):
            daemon.serve(install_signals=False)
        assert not sock.exists()
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
        assert not (tmp_path / "state/host-uid").exists()
    finally:
        shutil.rmtree(sdir, ignore_errors=True)


# --- #1657: batches staged during a socket cooldown ---------------------------
# Under load every cooldown emission spawned the package-importing cold CLI,
# and those spawns kept the CPU the daemon needed pegged. The fire-and-forget
# emitters now stage their finalized batch in state/plane/staged/ instead, and
# the daemon replays it. These pin the daemon's half; tests/test_plane_emit.sh
# pins when the shim stages at all.

def _stage(staged: Path, name: str, events: list) -> None:
    """A staged batch written the way the client writes one: whole, then
    renamed in, so the daemon never reads half a file."""
    staged.mkdir(parents=True, exist_ok=True)
    tmp = staged / f".{name}.tmp"
    tmp.write_text(json.dumps({"events": events}) + "\n")
    os.replace(tmp, staged / name)


def _until(pred, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(f"not true within {timeout}s")


@pytest.mark.parametrize("daemon_at_emit", [True, False])
def test_a_cooldown_batch_lands_through_the_daemon_under_the_capture_policy(
        tmp_path: Path, scratch_plane_env, daemon_at_emit: bool):
    """The shim stages a policy-applied batch (S5a-04): the body a metadata
    fleet must not store never reaches the staged file. The daemon still lands
    it through emit_batch, the socket path's own call, never drain()."""
    initialize_plane(tmp_path)
    plane = tmp_path / "state" / "plane"
    plane.mkdir(parents=True, exist_ok=True)
    (plane / "capture.json").write_text('{"*": "metadata"}')
    sdir = scratch_plane_env.socket_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(tmp_path, socket_override=sock, drain_interval=9999)
    t = threading.Thread(target=lambda: daemon.serve(install_signals=False), daemon=True)
    if daemon_at_emit:
        t.start()
    try:
        if daemon_at_emit:
            _until(lambda: (plane / "staged").is_dir())
            (plane / ".socket-wedged").write_text(f"{int(time.time())}\n")
        staged = plane / "staged"
        shim = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "plane-emit.sh"
        r = subprocess.run(
            ["bash", str(shim)],
            input=json.dumps({"events": [_comm("c", body="secret content")]}),
            capture_output=True, text=True,
            env={**os.environ, **scratch_plane_env(tmp_path, socket=sock),
                 "PLANE_EMIT_COOLDOWN_STAGE": "1",
                 "PLANE_EMIT_CLI": "false"},
        )
        assert r.returncode == 6, r.stderr
        if not daemon_at_emit:
            batches = list(staged.glob("*.batch"))
            assert len(batches) == 1
            text = batches[0].read_text()
            assert "secret content" not in text and '"body_sha256"' in text
            t.start()  # startup/interval replay must apply capture policy

        def landed():
            conn = connect(db_path(tmp_path))
            try:
                return conn.execute("SELECT body, privacy FROM communications").fetchone()
            finally:
                conn.close()

        row = _until(landed)
        assert row["body"] is None and row["privacy"] == "metadata"
        # The daemon removes the batch only after its row is committed.
        _until(lambda: not list(staged.glob("*.batch")))
    finally:
        daemon.stop()
        if t.ident is not None:
            t.join(timeout=10)
            assert not t.is_alive(), "daemon did not stop"


def test_a_staged_batch_replayed_twice_lands_once(running):
    """A daemon killed between a staged batch's commit and its unlink replays
    it again; the pre-minted event_id must make that a duplicate, not a
    second row."""
    root, _sock, _ = running
    staged = root / "state" / "plane" / "staged"
    ev = {**_comm("d"), "event_id": mint_event_id()}
    _stage(staged, f"1-{ev['event_id']}.batch", [ev])
    _stage(staged, f"2-{ev['event_id']}.batch", [ev])
    _until(lambda: not list(staged.glob("*.batch")))
    conn = connect(db_path(root))
    n = conn.execute("SELECT COUNT(*) FROM communications WHERE event_id = ?",
                     (ev["event_id"],)).fetchone()[0]
    conn.close()
    assert n == 1


def test_a_refused_staged_batch_is_quarantined_not_retried(running):
    """Left in place, a batch the contract refuses fails again on every tick;
    deleted, it is a record dropped in silence. It goes to the spool's
    quarantine with its reason, and the daemon keeps serving."""
    root, sock, _ = running
    staged = root / "state" / "plane" / "staged"
    bad = _comm("e")
    bad["payload"]["message_class"] = "not-a-class"
    _stage(staged, "1-bad.batch", [bad])
    _until(lambda: not list(staged.glob("*.batch")))
    reasons = list((root / "state" / "plane" / "spool" / "quarantine").glob("*.reason"))
    assert len(reasons) == 1 and "contract" in reasons[0].read_text()
    assert send_batch(sock, [_comm("f")])["ok"] is True


@pytest.mark.parametrize("bad", [[1], [_comm("a"), None]])
def test_malformed_staged_event_does_not_block_the_next_batch(tmp_path, bad):
    """#1657: reject the whole malformed batch and keep replaying in order."""
    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    _stage(staged, "1-bad.batch", bad)
    good = {**_comm("b"), "event_id": mint_event_id()}
    _stage(staged, "2-good.batch", [good])
    _stage(staged, "3-retry.batch", [good])

    report = _replay(tmp_path)

    assert report.quarantined == report.committed == report.duplicates == 1, report
    assert not list(staged.glob("*.batch"))
    quarantine = staged.parent / "spool" / "quarantine"
    assert json.loads((quarantine / "1-bad.json").read_bytes()) == {"events": bad}
    assert "malformed batch" in (quarantine / "1-bad.json.reason").read_text()
    conn = connect(db_path(tmp_path))
    try:
        assert [r[0] for r in conn.execute("SELECT event_id FROM communications")] == [good["event_id"]]
    finally:
        conn.close()


def test_failed_staged_quarantine_keeps_serving_until_repair(running, monkeypatch):
    """#1657: a storage fault must not take down the listener on every replay."""
    root, sock, daemon = running
    advance = _move_the_daemon_clock(monkeypatch)
    staged = root / "state" / "plane" / "staged"
    quarantine = spool_dir(root) / "quarantine"
    quarantine.write_text("not a directory")
    _stage(staged, "1-bad.batch", [1])
    good = {**_comm("b"), "event_id": mint_event_id()}
    _stage(staged, "2-good.batch", [good])
    _stage(staged, "3-retry.batch", [good])

    _until(lambda: daemon._next_replay > time.monotonic() + 10)
    fresh = send_batch(sock, [_comm("c")])["results"][0]
    assert fresh["status"] == "committed"
    assert len(list(staged.glob("*.batch"))) == 3

    quarantine.unlink()
    advance(30)
    _one_turn(sock)
    _until(lambda: not list(staged.glob("*.batch")))
    assert json.loads((quarantine / "1-bad.json").read_bytes()) == {"events": [1]}
    assert "malformed batch" in (quarantine / "1-bad.json.reason").read_text()
    conn = connect(db_path(root))
    try:
        ids = [r[0] for r in conn.execute("SELECT event_id FROM communications ORDER BY ingest_seq")]
        assert ids == [fresh["event_id"], good["event_id"]]
    finally:
        conn.close()


@pytest.mark.parametrize("failed_parent", ["plane", "spool"])
def test_staged_quarantine_retries_first_use_parent_sync(tmp_path, monkeypatch, failed_parent):
    from claudlobby.plane import spool

    plane = initialize_plane(tmp_path).parent
    staged = plane / "staged"
    if failed_parent == "spool":
        spool_dir(tmp_path)
    _stage(staged, "1-bad.batch", [1])
    _stage(staged, "2-good.batch", [_comm("b")])
    sync = spool._fsync_dir
    broken = True
    calls = []

    def sync_parent(directory):
        calls.append(directory.name)
        if broken and directory.name == failed_parent:
            raise OSError("failed to sync newly created directory entry")
        sync(directory)

    monkeypatch.setattr(spool, "_fsync_dir", sync_parent)
    daemon = PlaneDaemon(tmp_path)
    try:
        for _ in range(2):
            report = daemon._replay_staged()
            assert report.error == "OSError" and report.quarantined == report.committed == 0
            assert sorted(p.name for p in staged.iterdir()) == ["1-bad.batch", "2-good.batch"]
        broken = False
        calls.clear()
        repaired = daemon._replay_staged()
        assert calls.index(failed_parent) < calls.index("quarantine") < calls.index("staged")
        assert not repaired.error and repaired.quarantined == repaired.committed == 1
    finally:
        daemon.writer.close()


@pytest.mark.parametrize("failed_dir", ["quarantine", "staged"])
def test_failed_staged_quarantine_sync_preserves_moved_batch(tmp_path, monkeypatch, failed_dir):
    from claudlobby.plane import spool

    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    quarantine = staged.parent / "spool" / "quarantine"
    target = quarantine / "1-bad.json"
    _stage(staged, "1-bad.batch", [1])
    _stage(staged, "2-good.batch", [_comm("b")])
    sync = spool._fsync_dir

    def fail_after_move(directory):
        if directory.name == failed_dir and target.exists():
            raise OSError("failed to sync after rename")
        sync(directory)

    daemon = PlaneDaemon(tmp_path)
    try:
        with monkeypatch.context() as fault:
            fault.setattr(spool, "_fsync_dir", fail_after_move)
            for _ in range(2):
                report = daemon._replay_staged()
                assert report.error == "OSError" and report.attempted == 1
                assert report.quarantined == report.committed == 0
                assert [p.name for p in staged.glob("*.batch")] == ["2-good.batch"]
                assert json.loads(target.read_bytes()) == {"events": [1]}
                assert "malformed batch" in (quarantine / "1-bad.json.reason").read_text()

        # Retrying a sync still requires the approved bytes and a free slot.
        refused = daemon._replay_staged(approved={"1-bad.batch": "0" * 64})
        assert refused.refused == ("1-bad.batch",) and not refused.attempted
        limited = daemon._replay_staged(max_batches=0)
        assert limited.limited and not limited.attempted
        original = target.read_bytes()
        target.write_bytes(original + b" ")
        changed = daemon._replay_staged()
        assert changed.error and not changed.quarantined and not changed.committed
        target.write_bytes(original)

        repaired = daemon._replay_staged(max_batches=1)
        assert repaired.quarantined == repaired.attempted == 1 and repaired.limited
        assert not repaired.error and not repaired.committed
        following = daemon._replay_staged()
        assert following.committed == 1 and following.quarantined == 0
        assert not list(staged.glob("*.batch"))
    finally:
        daemon.writer.close()


def test_staged_replay_keeps_batches_under_a_broken_capture_config_and_bounds_a_tick(tmp_path):
    """S5a-04: capture.json is an environment fault, so replay keeps the batch
    instead of quarantining it where nothing replays. S5a-01: a bounded tick
    stops starting batches and says so."""
    initialize_plane(tmp_path)
    plane = tmp_path / "state" / "plane"
    staged = plane / "staged"
    _stage(staged, "1-a.batch", [_comm("a")])
    _stage(staged, "2-b.batch", [_comm("b")])
    (plane / "capture.json").write_text('{"*": "metdata"}')
    daemon = PlaneDaemon(tmp_path)
    try:
        paused = daemon._replay_staged(max_batches=200)
        assert paused.error == "CaptureConfigError" and paused.quarantined == 0
        assert sorted(p.name for p in staged.glob("*.batch")) == ["1-a.batch", "2-b.batch"]
        assert not list((plane / "spool" / "quarantine").glob("*"))
        (plane / "capture.json").write_text('{"*": "metadata"}')
        # Existing identity conflicts are environment faults too: preserve the
        # batch, never overwrite the parent or quarantine accepted pending data.
        from claudlobby.plane.identity import resolve
        conn = daemon.writer.connection()
        resolve(conn, "fleet", "example-fleet", now="2026-09-30T00:00:00Z",
                parent_uid="host_" + "f" * 32)
        paused = daemon._replay_staged(max_batches=200)
        assert paused.error == "IdentityConflict" and paused.quarantined == 0
        assert len(list(staged.glob("*.batch"))) == 2
        conn.execute("UPDATE identity_registry SET parent_uid=NULL WHERE kind='fleet' AND alias='example-fleet'")
        tick = daemon._replay_staged(max_batches=1)
        assert tick.limited and tick.committed == 1
        assert [p.name for p in staged.glob("*.batch")] == ["2-b.batch"]
    finally:
        daemon.writer.close()


def _client_stage(staged: Path, *events: dict) -> None:
    """Stage a batch the way the socket client does once it has missed the
    socket: finalized, capture-policy-applied and named by its own writer."""
    import runpy
    client = runpy.run_path(str(Path(__file__).resolve().parent.parent
                                / "claudlobby/_runtime_scripts/plane-socket-client.py"))
    assert client["_stage_pending"](str(staged), client["_finalize"](list(events)),
                                    "socket transport: timeout") == 7


def _tool_call(n: int) -> dict:
    """A bot's tool call, the bulk of what the hooks stage under load."""
    from claudlobby.plane.fleet_events import fleet_event_request
    return fleet_event_request(
        "tool_call", fleet="example-fleet", subject_kind="actor", subject="bot:example-fleet/alpha",
        source="vitals", data={"event": "PreToolUse", "tool": "Bash", "n": n})


def _received(msg_id: str) -> dict:
    """The receiver hook's proof of a message, as the socket client sends it."""
    return {"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": "example-fleet",
            "payload": {"msg_id": msg_id, "attempt_no": 1, "carrier": "tmux", "destination": "alpha",
                        "state": "received", "received_bytes": 12, "received_sha256": "sha256:" + "a" * 64}}


def _landed(root: Path, msg_id: str) -> int:
    conn = connect(db_path(root))
    try:
        return conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'transmission' AND msg_id = ?",
                            (msg_id,)).fetchone()[0]
    finally:
        conn.close()


def test_replay_takes_a_staged_transmission_before_the_work_staged_ahead_of_it(tmp_path):
    """#2430. Under load nearly every hook emit stages, and replay took the queue
    oldest first, so a receiver's proof waited behind every tool call staged
    before it, and its receipt read "unavailable" until replay got there.
    Batches that hold a transmission now go first, oldest first among them, and
    the rest follow in their order. Two proofs, so a replay that took the newer
    one first fails here too (#2446)."""
    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    for n in range(5):
        _client_stage(staged, _tool_call(n))
    older, newer = "msg_" + "7" * 32, "msg_" + "8" * 32
    _client_stage(staged, _received(older))
    for n in range(5, 8):
        _client_stage(staged, _tool_call(n))
    _client_stage(staged, _received(newer))
    others = sorted(p.name for p in staged.glob("*.np.batch"))
    daemon = PlaneDaemon(tmp_path)
    try:
        ticks, landed = [], []
        for _ in range(3):
            ticks.append(daemon._replay_staged(max_batches=1))
            landed.append((_landed(tmp_path, older), _landed(tmp_path, newer)))
    finally:
        daemon.writer.close()
    assert all(tick.limited and tick.committed == 1 for tick in ticks), ticks
    assert landed == [(1, 0), (1, 1), (1, 1)], "a proof waited behind work staged before it, or the newer went first"
    assert sorted(p.name for p in staged.glob("*.batch")) == others[1:], "the rest went out of order"


# --- #2446: a proof the daemon spooled is tried again soon ----------------------

class _Full(sqlite3.OperationalError):
    sqlite_errorcode = 13                # SQLITE_FULL: retryable, so emit_batch spools


def _full(conn, items, **kwargs):
    raise _Full("synthetic full condition")


def _fill_the_disk_for_batches(monkeypatch):
    """Every batch the daemon ingests through emit_batch fails as on a full
    disk, and spools, except the daemon's own lifecycle receipts."""
    from claudlobby.plane import emit_api
    real = emit_api.ingest_many

    def ingest(conn, items, **kwargs):
        if all(request.emitter == "plane-daemon" for request, _ in items):
            return real(conn, items, **kwargs)
        return _full(conn, items, **kwargs)
    monkeypatch.setattr(emit_api, "ingest_many", ingest)


@contextmanager
def _serving(root: Path, *, drain_interval: float = 9999):
    """A live daemon on a short socket, with no interval drain in a test's time
    unless the test moves the daemon's clock past `drain_interval`."""
    sdir = _short_sock_dir()
    sock = sdir / "s"
    daemon = PlaneDaemon(root, socket_override=sock, drain_interval=drain_interval)
    t = threading.Thread(target=lambda: daemon.serve(install_signals=False), daemon=True)
    t.start()
    try:
        _until(sock.exists)
        yield sock
    finally:
        daemon.stop()
        t.join(timeout=10)
        shutil.rmtree(sdir, ignore_errors=True)
    assert not t.is_alive(), "daemon did not stop"


def _attempts(entry: Path):
    """A spool entry's attempt count; None while a drain has it claimed."""
    try:
        return json.loads(entry.read_text())["attempts"]
    except FileNotFoundError:
        return None


def _move_the_daemon_clock(monkeypatch):
    """Put daemon.py's time.monotonic() on real time plus an offset, and return
    advance(seconds), which adds to it. The daemon's deadlines stay the
    production ones and pass at the step a test names, never where a slow
    runner puts them (tests/deadline_clock.py does the same for the HTTP doors).
    The module's other `time` attributes are the real ones. Its client calls
    read this clock too, so advance only between requests."""
    from claudlobby.plane import daemon as dm
    offset = [0.0]
    clock = types.SimpleNamespace(**vars(time))
    clock.monotonic = lambda: time.monotonic() + offset[0]
    monkeypatch.setattr(dm, "time", clock)

    def advance(seconds):
        offset[0] += seconds
    return advance


# How long a probe that orders a test's steps waits for the daemon's answer.
# The probe waits out the round in progress, and a round's disk work can take
# seconds on a busy host: one retry's drain took 3.1 s, past the probe's own
# 2 s, which is for asking which daemon serves. So the probe gets the 30 s
# send_batch gives a batch, and a daemon that never answers still fails (#2460).
_ANSWER_S = 30.0


def _one_turn(sock: Path) -> None:
    """Return once the serve loop has gone round since the call. It runs the
    drains, the retry and the replay at the top of each round, and it is
    serial, so it accepts the second of two requests only after the round that
    follows the first."""
    from claudlobby.plane import daemon as dm
    for _ in range(2):
        assert dm.probe_daemon_info(sock, timeout=_ANSWER_S) is not None, "the daemon did not answer a probe"


def test_a_proof_the_daemon_spooled_after_a_database_error_is_tried_again_soon(tmp_path, monkeypatch):
    """#2446. A batch spooled after a database error waited for the interval
    drain, up to 10 minutes, and a receiver's proof in it held its message's
    receipt "pending" all that time: its name is tagged, so the check finds it.
    A batch that may hold a transmission is now tried again
    SPOOLED_PROOF_RETRY_S after the daemon spooled it, whether it came in a
    live request or from staged replay."""
    from claudlobby.plane import daemon as dm
    _fill_the_disk_for_batches(monkeypatch)  # the spool's own drain commits: the disk has room again
    monkeypatch.setattr(dm, "SPOOLED_PROOF_RETRY_S", 1.0, raising=False)
    initialize_plane(tmp_path)
    staged_proof, live_proof = "msg_" + "7" * 32, "msg_" + "8" * 32
    _client_stage(tmp_path / "state" / "plane" / "staged", _received(staged_proof))
    with _serving(tmp_path) as sock:
        reply = send_batch(sock, [_received(live_proof)])["results"][0]
        assert reply["status"] == "spooled", reply
        _until(lambda: _landed(tmp_path, staged_proof) and _landed(tmp_path, live_proof))
    assert not list(spool_dir(tmp_path).glob("*.json"))


def test_a_spooled_proof_is_tried_again_once_and_other_work_waits_for_the_interval(tmp_path, monkeypatch):
    """#2446. The retry must not spend the spool's attempts: a drain counts one
    against each entry it cannot ingest, and at five it quarantines the entry,
    where nothing replays it. So a batch that may hold a transmission is tried
    again once, and other work waits for the interval drain, as before."""
    from claudlobby.plane import daemon as dm, spool
    _fill_the_disk_for_batches(monkeypatch)
    monkeypatch.setattr(spool, "ingest_many", _full)  # and the disk stays full
    monkeypatch.setattr(dm, "SPOOLED_PROOF_RETRY_S", 1.0, raising=False)
    initialize_plane(tmp_path)
    with _serving(tmp_path) as sock:
        proof = Path(send_batch(sock, [_received("msg_" + "7" * 32)])["results"][0]["detail"])
        other = Path(send_batch(sock, [_tool_call(1)])["results"][0]["detail"])
        _until(lambda: _attempts(proof) == 1)
        time.sleep(3.0)  # three retry periods more
        assert (_attempts(proof), _attempts(other)) == (1, 0)


def test_the_retry_of_a_spooled_proof_never_puts_the_interval_drain_off(tmp_path, monkeypatch):
    """#2460. Only the interval drain takes other spooled work, one interval
    after the last interval drain. A proof's retry is not that drain and must
    not move its deadline: proofs spooling less than an interval apart would
    then put the other work off for as long as they kept coming."""
    from claudlobby.plane import daemon as dm
    _fill_the_disk_for_batches(monkeypatch)  # the spool's own drain commits: the disk has room again
    advance = _move_the_daemon_clock(monkeypatch)
    initialize_plane(tmp_path)
    proof = "msg_" + "7" * 32
    with _serving(tmp_path, drain_interval=dm.DEFAULT_DRAIN_INTERVAL) as sock:  # from the startup drain
        other = Path(send_batch(sock, [_tool_call(1)])["results"][0]["detail"])
        assert send_batch(sock, [_received(proof)])["results"][0]["status"] == "spooled"
        # The daemon notes a spooled proof after it replies, and answers this probe only after that.
        assert dm.probe_daemon_info(sock, timeout=_ANSWER_S) is not None
        advance(dm.SPOOLED_PROOF_RETRY_S)
        _one_turn(sock)
        assert _landed(tmp_path, proof) and other.exists(), "the retry did not run, or took the other work"
        advance(dm.DEFAULT_DRAIN_INTERVAL - dm.SPOOLED_PROOF_RETRY_S)
        _one_turn(sock)
        assert not other.exists(), "the interval drain did not run one interval after the startup drain"


def test_a_spooled_proof_is_not_tried_again_once_a_controlled_drain_has_begun(tmp_path, monkeypatch):
    """#2460. A cutover's controlled drain (drain_pending) reports what each
    queue still holds, and the cutover decides on that report, so from then on
    the serve loop takes nothing by itself. That includes the retry of a proof
    spooled before the drain began: run, it would ingest an entry the report
    says remains."""
    from claudlobby.plane import daemon as dm
    _fill_the_disk_for_batches(monkeypatch)  # the spool's own drain commits: the disk has room again
    advance = _move_the_daemon_clock(monkeypatch)
    initialize_plane(tmp_path)
    # A controlled drain binds the executing Git installation. As in the test below, only the
    # observation of the Git identity is substituted; the drain and ingest are real.
    identity = dm._serving_identity(tmp_path)
    identity.update(source_revision="a" * 40, installation=str(tmp_path / "installation"))
    monkeypatch.setattr(dm, "_serving_identity", lambda _: identity)
    proof = "msg_" + "7" * 32
    with _serving(tmp_path) as sock:
        entry = Path(send_batch(sock, [_received(proof)])["results"][0]["detail"])
        expected = dm.probe_daemon_info(sock, timeout=_ANSWER_S)
        report = dm.drain_daemon(sock, expected=expected, approved={"spool": {}, "staged": {}})
        assert report["ok"] and report["retained"]["spool"] == [entry.name], report
        advance(dm.SPOOLED_PROOF_RETRY_S)
        _one_turn(sock)
        assert (_attempts(entry), _landed(tmp_path, proof)) == (0, 0), "the retry ran after the controlled drain"


def test_controlled_drain_waits_for_automatic_orphan_sync(tmp_path, monkeypatch):
    from claudlobby.plane import daemon as dm, spool

    staged = initialize_plane(tmp_path).parent / "staged"
    orphan = _orphan(staged, ".torn.tmp", '{"events": [', dm.STAGED_ORPHAN_AGE_S + 60)
    digest = hashlib.sha256(orphan.read_bytes()).hexdigest()
    identity = dm._serving_identity(tmp_path)
    identity.update(source_revision="a" * 40, installation=str(tmp_path / "installation"))
    monkeypatch.setattr(dm, "_serving_identity", lambda _: identity)
    advance = _move_the_daemon_clock(monkeypatch)
    sync = spool._fsync_dir

    def fail_after_move(directory):
        if directory == staged:
            raise OSError("failed to sync orphan rename")
        sync(directory)

    monkeypatch.setattr(spool, "_fsync_dir", fail_after_move)
    with _serving(tmp_path) as sock:
        expected = dm.probe_daemon_info(sock, timeout=_ANSWER_S)

        def control(approved):
            return dm.drain_daemon(sock, expected=expected, approved={"spool": {}, "staged": approved})

        assert not orphan.exists()
        refused = control({})
        assert not refused["ok"] and refused["code"] == "quarantine_sync_pending"
        assert not refused["controlled_drain"]
        assert control({orphan.name: digest})["code"] == "bad_request"
        monkeypatch.setattr(spool, "_fsync_dir", sync)
        advance(30)
        _one_turn(sock)
        frozen = control({})
        assert frozen["ok"] and frozen["retained"]["quarantine"] == ["torn.json"]
        _stage(staged, "approved.batch", [_comm("b")])
        path = staged / "approved.batch"
        approved = control({path.name: hashlib.sha256(path.read_bytes()).hexdigest()})
        assert approved["ok"] and approved["reports"]["staged"]["committed"] == 1


def test_controlled_drain_binds_old_identity_and_reviewed_batches_with_retained_evidence(tmp_path, monkeypatch):
    from claudlobby.plane import daemon as dm
    from claudlobby.plane.emit_api import _finalize

    initialize_plane(tmp_path)
    # Identity binding is the existing managed Git runtime owner. This fixture only
    # substitutes its observation; queue replay/validation/ingest are real.
    identity = dm._serving_identity(tmp_path)
    identity.update(source_revision="a" * 40, installation=str(tmp_path / "installation"))
    monkeypatch.setattr(dm, "_serving_identity", lambda _: identity)
    daemon = PlaneDaemon(tmp_path)
    expected = daemon.serving_info()
    monkeypatch.setattr(dm, "_serving_identity", lambda _: {**identity, "source_revision": "c" * 40})
    assert daemon.serving_info() == expected  # selection changes cannot relabel a serving process
    staged = tmp_path / "state/plane/staged"

    def work(suffix):
        return _finalize({"event_type": "work_item", "emitter": "old-task-writer", "fleet": "example-fleet",
                          "payload": {"work_item_id": "wi_" + suffix * 32, "title": "old conditional work",
                                      "created_by": "bot:example-fleet/alpha", "workstream_id": "ws-test"}})

    spool = spool_write(tmp_path, [work("1")], "previous outage")
    _stage(staged, "approved.batch", [work("2")])
    _stage(staged, "retained.batch", [work("3")])
    _stage(staged, "poison.batch", [{**work("4"), "payload": {}}])
    approved = {"spool": {spool.name: hashlib.sha256(spool.read_bytes()).hexdigest()},
                "staged": {"approved.batch": hashlib.sha256((staged / "approved.batch").read_bytes()).hexdigest()}}
    try:
        refused = daemon.drain_pending(expected={**expected, "source_revision": "d" * 40}, approved=approved)
        assert refused["code"] == "release_mismatch" and not daemon._controlled_drain
        frozen = daemon.drain_pending(expected=expected, approved={"spool": {}, "staged": {}})
        assert frozen["ok"] and daemon._controlled_drain and spool.exists()
        first = daemon.drain_pending(expected=expected, approved=approved, max_batches=1)
        assert first["reports"]["spool"]["attempted"] == first["reports"]["spool"]["committed"] == 1
        assert first["reports"]["staged"]["attempted"] == 0 and first["reports"]["staged"]["limited"]
        assert first["retained"]["staged"] == ["approved.batch", "poison.batch", "retained.batch"]
        approved["spool"] = {}  # its committed result was observed, not inferred from absence

        path = staged / "approved.batch"
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        changed = daemon.drain_pending(expected=expected, approved=approved)
        assert not changed["ok"] and changed["reports"]["staged"]["refused"] == (path.name,)
        assert path.read_bytes() == original + b" "
        approved["staged"][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        approved["staged"]["poison.batch"] = hashlib.sha256((staged / "poison.batch").read_bytes()).hexdigest()
        last = daemon.drain_pending(expected=expected, approved=approved)
        assert last["reports"]["staged"]["committed"] == last["reports"]["staged"]["quarantined"] == 1
        assert last["retained"]["staged"] == ["retained.batch"]
        assert last["retained"]["quarantine"] == ["poison.json"]
        assert last["conditional_resolution"] == "requires_coordinator_inventory"

        # A queue that becomes unreadable must never appear empty/safe.
        (staged / "retained.batch").unlink()
        staged.rmdir()
        staged.write_text("unreadable queue node")
        blocked = daemon.drain_pending(expected=expected, approved={"spool": {}, "staged": {}})
        assert not blocked["ok"] and blocked["retained"]["staged"] is None

        # PlaneDowngradeExit subclasses DowngradeError: the control boundary
        # must reply with the existing taxonomy and propagate it to serve().
        def stale(**_):
            raise daemon._downgrade_exit(dm.DowngradeError("schema changed during drain"))
        monkeypatch.setattr(daemon, "_replay_staged", stale)
        control = {"control": "drain-v1", "expected": expected, "approved": approved,
                   "max_batches": 1, "timeout": 1.0}
        monkeypatch.setattr(dm, "_peer_uid", lambda _: None)
        monkeypatch.setattr(dm, "_recv_line", lambda _: json.dumps(control).encode())
        replies = []
        monkeypatch.setattr(daemon, "_reply", lambda _, reply: replies.append(reply))
        with pytest.raises(dm.PlaneDowngradeExit):
            daemon._handle(object())
        assert replies[-1]["code"] == "downgrade"
    finally:
        daemon.writer.close()
def _orphan(staged: Path, name: str, text: str, age_s: float) -> Path:
    """What a stage killed between its write and its rename leaves behind."""
    staged.mkdir(parents=True, exist_ok=True)
    f = staged / name
    f.write_text(text)
    t = time.time() - age_s
    os.utime(f, (t, t))
    return f


def test_an_orphaned_stage_is_replayed_not_lost(running):
    """#1657 follow-up 2, measured on the Pi: a stage killed between its write
    and its rename leaves `.<event id>.tmp`, and the daemon replayed only
    `*.batch`, so the event was lost -- 21 in two days, none of them on the
    plane, each written a few seconds before a counted 10 s reap. An old one
    is a finished batch with pre-minted ids: replay it, never delete it."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    root, _sock, _ = running
    staged = root / "state" / "plane" / "staged"
    ev = {**_comm("7"), "event_id": mint_event_id()}
    orphan = _orphan(staged, f".{ev['event_id']}.tmp",
                     json.dumps({"events": [ev]}) + "\n", STAGED_ORPHAN_AGE_S + 60)
    _until(lambda: not orphan.exists(), timeout=10)
    conn = connect(db_path(root))
    try:
        n = conn.execute("SELECT COUNT(*) FROM communications WHERE event_id = ?",
                         (ev["event_id"],)).fetchone()[0]
    finally:
        conn.close()
    assert n == 1


def test_a_young_tmp_is_left_to_its_stager(running):
    """A `.tmp` may be a stage still inside its fsync, with the rename to
    come: read now, it would race its own writer. A sentinel batch landing
    proves a replay tick ran while the young file was there."""
    root, _sock, _ = running
    staged = root / "state" / "plane" / "staged"
    ev = {**_comm("8"), "event_id": mint_event_id()}
    young = _orphan(staged, f".{ev['event_id']}.tmp",
                    json.dumps({"events": [ev]}) + "\n", 0)
    sentinel = {**_comm("9"), "event_id": mint_event_id()}
    _stage(staged, f"1-{sentinel['event_id']}.batch", [sentinel])
    _until(lambda: not list(staged.glob("*.batch")))
    assert young.exists()
    conn = connect(db_path(root))
    try:
        n = conn.execute("SELECT COUNT(*) FROM communications WHERE event_id = ?",
                         (ev["event_id"],)).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_an_orphan_that_is_not_a_batch_is_quarantined(running):
    """An orphan that is not a batch goes to the quarantine with its reason,
    under a name a listing shows (not a dotfile), and the daemon keeps serving.
    This one is empty, but its name is the older form with no writer pid, so
    nothing proves its writer gone: it is not counted as a lost stage (#2164)."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    root, sock, _ = running
    staged = root / "state" / "plane" / "staged"
    orphan = _orphan(staged, ".ev_" + "0" * 32 + ".tmp", "", STAGED_ORPHAN_AGE_S + 60)
    _until(lambda: not orphan.exists(), timeout=10)
    names = {f.name for f in (root / "state" / "plane" / "spool" / "quarantine").iterdir()}
    assert "ev_" + "0" * 32 + ".json" in names, names
    assert "ev_" + "0" * 32 + ".json.reason" in names, names
    assert send_batch(sock, [_comm("a")])["ok"] is True



def _dead_pid() -> int:
    """A pid that ran and is gone: a child, waited for."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert child.wait() == 0
    return child.pid


def _stage_killed_before_its_write(staged: Path, lead: str) -> Path:
    """Run the client's own `_stage` in a child that dies right after creating
    its temp file, before writing a byte: its `fchmod` ends the process with
    `os._exit`, which, like the bounded emit's SIGKILL, runs no cleanup.
    Returns what the child leaves behind."""
    client = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts/plane-socket-client.py"
    payload = json.dumps({"events": [{**_comm("k"), "event_id": lead}]})
    script = ("import importlib.util, os, sys\n"
              "spec = importlib.util.spec_from_file_location('psc', sys.argv[1])\n"
              "psc = importlib.util.module_from_spec(spec)\n"
              "spec.loader.exec_module(psc)\n"
              "os.fchmod = lambda *_: os._exit(137)\n"
              "psc._stage(sys.argv[2], sys.argv[3], sys.argv[4])\n")
    r = subprocess.run([sys.executable, "-c", script, str(client), str(staged), payload, lead],
                       capture_output=True, text=True)
    assert r.returncode == 137, (r.returncode, r.stderr)
    left = list(staged.iterdir())
    assert len(left) == 1, left
    return left[0]


def _replay(root: Path):
    daemon = PlaneDaemon(root)
    try:
        return daemon._replay_staged(max_batches=200)
    finally:
        daemon.writer.close()


def _quarantined(root: Path) -> set:
    q = root / "state" / "plane" / "spool" / "quarantine"
    return {f.name for f in q.iterdir()} if q.is_dir() else set()


def test_a_stage_killed_before_its_write_is_counted_lost_not_quarantined(tmp_path):
    """#2164: a stager reaped between creating its temp file and writing it
    leaves an empty file, and replay quarantined it as a malformed batch, so
    the event was lost and counted nowhere (5 on the Pi from 2026-10-02 to
    10-05). The empty file is the only record of that loss, so replay counts
    it: the file goes, and a stage_empty row in .emit-losses stays, which
    plane doctor reads as an emit NOT recorded."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    initialize_plane(tmp_path)
    plane = tmp_path / "state" / "plane"
    staged = plane / "staged"
    lead = mint_event_id()
    left = _stage_killed_before_its_write(staged, lead)
    # What a reap in that window leaves: an empty temp named for its stager.
    assert left.name.startswith(".") and left.name.endswith(".tmp") and lead in left.name, left.name
    assert left.stat().st_size == 0
    t = time.time() - STAGED_ORPHAN_AGE_S - 60
    os.utime(left, (t, t))

    report = _replay(tmp_path)

    assert not _quarantined(tmp_path), "an empty stage was quarantined as a malformed batch"
    assert not list(staged.iterdir()), "the empty stage was left in the staged queue"
    rows = [row.split("\t") for row in (plane / ".emit-losses").read_text().splitlines()]
    assert [(row[1], row[3]) for row in rows] == [("stage_empty", left.name)], rows
    assert report.lost == 1 and report.quarantined == 0, report
    doctor = _doctor(tmp_path)
    assert "1 emit(s) NOT recorded (stage_empty)" in doctor.stdout, doctor.stdout


def test_an_empty_stage_whose_writer_may_still_run_is_quarantined_as_before(tmp_path):
    """Size 0 proves that no write completed only once the writer is gone: a
    stager still alive past the hour could yet write. A pid that is running
    (this test's own, standing for a reused one) cannot prove that, so replay
    keeps today's handling and counts nothing."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    stem = f"{time.time_ns()}-{mint_event_id()}.batch.{os.getpid()}"
    _orphan(staged, f".{stem}.tmp", "", STAGED_ORPHAN_AGE_S + 60)

    report = _replay(tmp_path)

    assert f"{stem}.json" in _quarantined(tmp_path), _quarantined(tmp_path)
    assert not (tmp_path / "state" / "plane" / ".emit-losses").exists()
    assert report.quarantined == 1, report


def test_a_torn_stage_is_quarantined_not_counted(tmp_path):
    """A stage that wrote part of its batch has bytes worth reading: it stays a
    malformed batch in the quarantine, even with its writer gone."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    stem = f"{time.time_ns()}-{mint_event_id()}.batch.{_dead_pid()}"
    _orphan(staged, f".{stem}.tmp", '{"events": [{"event_type"', STAGED_ORPHAN_AGE_S + 60)

    report = _replay(tmp_path)

    assert f"{stem}.json" in _quarantined(tmp_path), _quarantined(tmp_path)
    assert not (tmp_path / "state" / "plane" / ".emit-losses").exists()
    assert report.quarantined == 1, report


def test_a_loss_that_cannot_be_recorded_leaves_the_stage_quarantined(tmp_path):
    """The empty file goes only once its loss row is written. With
    .emit-losses unwritable (a directory in its place), replay quarantines it
    as before rather than drop the only record of the loss."""
    from claudlobby.plane.daemon import STAGED_ORPHAN_AGE_S

    initialize_plane(tmp_path)
    plane = tmp_path / "state" / "plane"
    (plane / ".emit-losses").mkdir(parents=True)
    stem = f"{time.time_ns()}-{mint_event_id()}.batch.{_dead_pid()}"
    _orphan(plane / "staged", f".{stem}.tmp", "", STAGED_ORPHAN_AGE_S + 60)

    report = _replay(tmp_path)

    assert f"{stem}.json" in _quarantined(tmp_path), _quarantined(tmp_path)
    assert report.quarantined == 1, report


def test_a_young_empty_stage_is_left_to_its_stager(tmp_path):
    """Under the hour gate an empty temp may be a stage still inside its
    create or write: replay leaves it, counted nowhere, whatever its pid."""
    initialize_plane(tmp_path)
    staged = tmp_path / "state" / "plane" / "staged"
    young = _orphan(staged, f".{time.time_ns()}-{mint_event_id()}.batch.{_dead_pid()}.tmp", "", 0)

    _replay(tmp_path)

    assert young.exists()
    assert not _quarantined(tmp_path)
    assert not (tmp_path / "state" / "plane" / ".emit-losses").exists()
