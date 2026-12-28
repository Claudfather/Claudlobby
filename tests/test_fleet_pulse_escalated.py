"""fleet-pulse pages each ESCALATION once (chunk M-B, #1481).

`escalated` is a manager asking the human a question about one task, and it is
NON-terminal by ruling: the row stays open while the human decides. Nothing in
the open set, the overdue set or the critical-events read can see it, so this
sweep leg is the only thing between a manager's raise and an operator who never
hears about it.

The three properties, each driven through the REAL sweep against a throwaway
plane (the events-plane suite's rig; one stub, `tg-post.sh`, which captures the
page instead of sending it):

  * paged ONCE per escalation, keyed by EVENT ID — a question is not a burst,
    and re-paging it every ten minutes is how a channel gets muted;
  * the marker is dropped when the row LEAVES the read (any act clears the arm),
    so a genuine re-escalation pages again — the state follows the plane rather
    than a clock;
  * a REFUSED read is not "nothing escalated": it pages its own guard and, above
    all, touches no marker — otherwise an outage would silently drop every
    marker and re-page the whole backlog on recovery.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claudlobby.plane.emit_api import emit_batch
from claudlobby.task_state import TASK_EMITTER
from tests.plane_fixtures import F, REPO, _live_dispatch, _paths, plane_root
from tests.test_plane_events_door import _serving

LIB = REPO / "claudlobby/_runtime_scripts"
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None,
                                reason="fleet-pulse needs tmux")


def _pulse_lib(tmp_path, capture, *, lookup_stub=None):
    """The repo's claudlobby/_runtime_scripts/ with ONE stub: tg-post.sh appends its page to *capture*
    (and, for the refusal pin, a plane-lookup.py that refuses)."""
    libdir = tmp_path / "lib"
    libdir.mkdir(parents=True)
    for f in LIB.iterdir():
        if f.name == "tg-post.sh" or (lookup_stub and f.name == "plane-lookup.py"):
            continue
        (libdir / f.name).symlink_to(f)
    stub = libdir / "tg-post.sh"
    stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$1" >> "{capture}"\n')
    stub.chmod(0o755)
    if lookup_stub:
        (libdir / "plane-lookup.py").write_text(lookup_stub)
    return libdir


def _pulse(root, libdir, *, fleet=F, scratch_plane_env, serve=True, **extra):
    if not serve:
        return _pulse_with_socket(root, libdir, fleet=fleet, scratch_plane_env=scratch_plane_env,
                                  socket=None, **extra)
    with _serving(root, scratch_plane_env) as socket:
        return _pulse_with_socket(root, libdir, fleet=fleet, scratch_plane_env=scratch_plane_env,
                                  socket=socket, **extra)


def _pulse_with_socket(root, libdir, *, fleet, scratch_plane_env, socket, **extra):
    (root / ".claudlobby-harness-root").write_text(str(root.resolve()))
    env = {**scratch_plane_env(root, socket=socket), "HOME": str(root / "home"), "FLEET_NAME": fleet,
           "PLANE_EMIT_ENABLED": "1",

           "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "TMUX_TMPDIR": str(root / "tmux"),
           "FLEET_PULSE_ESCALATION_CHAT_ID": "-1001234567890",
           # the escalation chat's declared sender (#1771); without it the page is refused
           "FLEET_PULSE_ESCALATION_STATE_DIR": str(root / "escalation-sender"),
           # above the number of dead sandbox bots, so the burst detector's own
           # pages cannot be mistaken for this leg's
           "FLEET_PULSE_ESCALATION_THRESHOLD": "9", **extra}
    return subprocess.run([sys.executable, str(REPO / "harness/compose.py"), "--root", str(root),
                           "--fleet", fleet, "--pulse", "--record-plane", "--native-dir", str(libdir)],
                          capture_output=True, text=True, timeout=300, env=env)


def _scene(tmp_path):
    """The published manager w2 and worker w1, with one dispatch to w1."""
    root = plane_root(tmp_path)
    paths = _paths(root)
    (paths.runtime_bots / "w2").mkdir(parents=True, exist_ok=True)
    (paths.runtime_bots / "w2" / "bot.conf").write_text("TMUX_SOCKET=esc-none-w2\n")
    (paths.runtime_bots / "w1" / "data").mkdir(parents=True, exist_ok=True)
    (paths.runtime_bots / "w1" / "bot.conf").write_text("TMUX_SOCKET=esc-none-w1\n")
    (root / "tmux").mkdir()
    wi, asg, _msg = _live_dispatch(root, "1", "t-esc-0001",
                                   ts="2026-09-01T10:00:00Z", bot="w1")
    return root, paths, wi, asg


def _act(root, wi, asg, event, ts, *, fleet=F, emitter="task-act", **detail):
    out = emit_batch(root, [{
        "event_type": "task", "emitter": emitter, "fleet": fleet, "occurred_at": ts,
        "payload": {"work_item_id": wi, "assignment_id": asg, "event": event,
                    "actor": f"bot:{fleet}/mgr", **detail}}])
    assert all(o.status == "committed" for o in out), out
    return out[0].event_id


def _pages(capture: Path) -> list[str]:
    return [ln for ln in capture.read_text().splitlines() if ln] if capture.exists() else []


def _escalation_pages(capture: Path) -> list[str]:
    return [ln for ln in _pages(capture) if "escalated by" in ln]


def _seen(root: Path, fleet: str = F) -> set[str]:
    """The per-fleet escalation seen-file's content (F1's fix — one flat
    file per fleet under the HOST-GLOBAL `state/pulse/`, not a directory of
    per-assignment marker files shared by every fleet's sweep)."""
    f = root / "state" / "pulse" / f"{fleet}.escalated"
    return set(f.read_text().split()) if f.exists() else set()


@needs_tmux
def test_an_open_escalation_pages_the_operator_once(tmp_path, *, scratch_plane_env):
    root, paths, wi, asg = _scene(tmp_path)
    # A returned task is fleet-owned and queued: a raise has no assignment.
    _act(root, wi, asg, "returned_blocked", "2026-09-02T09:00:00Z", emitter=TASK_EMITTER)
    eid = _act(root, wi, None, "escalated", "2026-09-02T10:00:00Z", by="mgr",
               emitter=TASK_EMITTER, question="do we ship without the migration", stays=True)
    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path, capture)

    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr[-2000:]
    paged = _escalation_pages(capture)
    assert len(paged) == 1, _pages(capture) + [r.stderr[-1500:]]
    assert f"task {wi} escalated by mgr" in paged[0]
    assert "do we ship without the migration" in paged[0]
    assert eid in _seen(root)

    # ...and a second sweep, with the question still open while work went on, says nothing new
    _act(root, wi, None, "progress", "2026-09-02T11:00:00Z", emitter=TASK_EMITTER)
    r2 = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r2.returncode == 0, r2.stderr[-2000:]
    assert len(_escalation_pages(capture)) == 1 and eid in _seen(root), _pages(capture)


@needs_tmux
def test_an_answer_and_re_raise_between_sweeps_pages_again(tmp_path, *, scratch_plane_env):
    """An assignment-ID marker must not silence a later question on that assignment."""
    root, paths, wi, asg = _scene(tmp_path)
    eid = _act(root, wi, asg, "escalated", "2026-09-02T10:00:00Z", by="mgr", question="q1")
    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path, capture)
    _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1

    # Both events arrive between sweeps; the assignment itself stays the same.
    _act(root, wi, asg, "progress", "2026-09-02T11:00:00Z")
    newer = _act(root, wi, asg, "escalated", "2026-09-02T12:00:00Z", by="mgr", question="q2")
    r = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr[-2000:]
    paged = _escalation_pages(capture)
    assert len(paged) == 2 and "q2" in paged[1], paged
    assert eid not in _seen(root) and newer in _seen(root)


@needs_tmux
def test_a_terminal_act_never_pages(tmp_path, *, scratch_plane_env):
    """A withdrawn row is closed; the question died with it."""
    root, paths, wi, asg = _scene(tmp_path)
    _act(root, wi, asg, "escalated", "2026-09-02T10:00:00Z", by="mgr", question="q")
    _act(root, wi, asg, "cancelled", "2026-09-02T10:30:00Z", by="mgr", reason="moot")
    capture = tmp_path / "tg.log"
    r = _pulse(root, _pulse_lib(tmp_path, capture), scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr[-2000:]
    assert _escalation_pages(capture) == [], _pages(capture)


@needs_tmux
def test_a_refused_read_pages_its_own_guard_and_keeps_every_marker(tmp_path, *, scratch_plane_env):
    """Unreachable is not empty (the sweep's standing rule) — and dropping the
    markers on a refusal would re-page the whole backlog on recovery."""
    root, paths, wi, asg = _scene(tmp_path)
    eid = _act(root, wi, asg, "escalated", "2026-09-02T10:00:00Z", by="mgr", question="q")
    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path, capture)
    _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1

    refusing = _pulse_lib(
        tmp_path / "refuse", capture,
        lookup_stub=('import sys\n'
                     'print("plane-lookup: UNREACHABLE (stub)", file=sys.stderr)\n'
                     'sys.exit(3)\n'))
    r = _pulse(root, refusing, scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr[-2000:]
    assert "escalated reader UNREACHABLE" in r.stderr
    assert any("escalated-task reader for f is UNREACHABLE" in p
               for p in _pages(capture)), _pages(capture)
    assert eid in _seen(root)
    # the question itself is not re-paged by the outage
    assert len(_escalation_pages(capture)) == 1


@needs_tmux
def test_two_fleets_each_page_their_own_and_never_touch_the_others_marker(tmp_path, *, scratch_plane_env):
    """F1: `state_dir` is HOST-GLOBAL (one root, several fleets), so a marker
    keyed by assignment id alone in ONE shared directory meant fleet A's
    "forget" loop — built from A's own read — deleted fleet B's markers too,
    re-paging every open escalation on B's very next sweep (reproduced
    pre-fix). Two fleets sharing one root, one escalation each: each pages
    once, and fleet A's second sweep pages nothing new — proving A's sweep
    never touched B's file and vice versa."""
    root, paths, wi_f, asg_f = _scene(tmp_path)
    g = "g"
    (root / "local" / g / "runtime" / "bots" / "w1" / "data").mkdir(parents=True, exist_ok=True)
    (root / "local" / g / "runtime" / "bots" / "w1" / "bot.conf").write_text(
        "TMUX_SOCKET=esc-none-g-w1\n")
    (root / "local" / g / "fleet.yaml").write_text(
        "fleet:\n  manager: w1\n  name: g\n  service_prefix: com.test\n  bots:\n"
        "    w1:\n      expertise: [software-engineering]\n")
    wi_g, asg_g, _msg = _live_dispatch(root, "9", "t-esc-g001",
                                       ts="2026-09-01T10:00:00Z", bot="w1", fleet=g)
    eid_f = _act(root, wi_f, asg_f, "escalated", "2026-09-02T10:00:00Z", by="mgr", question="qf")
    eid_g = _act(root, wi_g, asg_g, "escalated", "2026-09-02T10:00:00Z", by="mgr", question="qg",
         fleet=g)

    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path, capture)

    r_f = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r_f.returncode == 0, r_f.stderr[-2000:]
    r_g = _pulse(root, libdir, fleet=g, scratch_plane_env=scratch_plane_env)
    assert r_g.returncode == 0, r_g.stderr[-2000:]
    paged = _escalation_pages(capture)
    assert len(paged) == 2, paged
    assert any(wi_f in p for p in paged)
    assert any(wi_g in p for p in paged)
    assert eid_f in _seen(root, F) and eid_g in _seen(root, g)
    # each fleet's marker file holds ONLY its own row — the shared
    # host-global state_dir never let one fleet's file absorb the other's
    assert eid_g not in _seen(root, F) and eid_f not in _seen(root, g)

    # fleet f's second sweep must page NOTHING new: g's sweep (and its own
    # forget loop) never touched f's per-fleet seen-file.
    r_f2 = _pulse(root, libdir, scratch_plane_env=scratch_plane_env)
    assert r_f2.returncode == 0, r_f2.stderr[-2000:]
    assert len(_escalation_pages(capture)) == 2, _pages(capture)


@needs_tmux
def test_two_fleets_hit_at_once_each_page_their_own(tmp_path, *, scratch_plane_env):
    """#1903: every marker that debounces a fleet-pulse page lives in the
    HOST-GLOBAL `state/pulse`, so one kept under a name without the fleet was
    shared by every fleet's sweep. Measured on a same-instant run: two fleets,
    each with a real session_missing burst, and in 9 of 10 rounds only one
    paged -- the first page's marker was the second fleet's debounce.

    Two fleets on one root, both with a bot named w1 (#526 allows it), so the
    fleet named in the page is the only thing telling the two apart. Every
    step's new pages are recorded and compared whole, so a regression shows
    every step it moved:
      * the burst debounce, both ways: a fleet with no burst of a type takes
        the "condition cleared" branch without clearing the other fleet's
        marker (which re-paged it every pass), and two fleets bursting the
        same type in one window both page;
      * the reader-outage debounce: one outage pages both fleets;
      * the summary: each fleet keeps its own table."""
    root, paths, _wi, _asg = _scene(tmp_path)
    g = "g"
    (root / "local" / g / "runtime" / "bots" / "w1" / "data").mkdir(parents=True, exist_ok=True)
    (root / "local" / g / "runtime" / "bots" / "w1" / "bot.conf").write_text(
        "TMUX_SOCKET=esc-none-g-w1\n")
    (root / "local" / g / "fleet.yaml").write_text(
        "fleet:\n  manager: w1\n  name: g\n  service_prefix: com.test\n  bots:\n"
        "    w1:\n      expertise: [software-engineering]\n")
    _live_dispatch(root, "9", "t-1903-g001", ts="2026-09-01T10:00:00Z", bot="w1", fleet=g)
    # f alone also carries a bridge_down burst, through the real door
    f_w1 = paths.runtime_bots / "w1"
    with _serving(root, scratch_plane_env) as socket:
        seed = subprocess.run(
            ["bash", "-c", f'. "{LIB}/lib-common.sh"; emit_fleet_event bridge_down pulse "{{}}" "{f_w1}" w1'],
            capture_output=True, text=True, timeout=180,
            env={**scratch_plane_env(root, socket=socket), "HOME": str(root / "home"),
                 "FLEET_NAME": F, "PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    assert seed.returncode == 0, seed.stderr[-1000:]

    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path, capture)

    # This data-only scene has no native placement. Its native inventory is
    # empty; task, event and error reads still use their real public doors.
    common = libdir / "lib-common.sh"
    common.unlink()
    common.write_text((LIB / "lib-common.sh").read_text() + r'''
claudlobby_cli() {
    case "$*" in
        *"host supervision failed") printf '%s\n' '{"ok":true,"data":{"units":[]}}' ;;
        *) "$CLAUDLOBBY_CLI" "$@" ;;
    esac
}
''')

    def sweep(fleet, threshold="1", *, serve=True):
        n = len(_pages(capture))
        r = _pulse(root, libdir, fleet=fleet, serve=serve,
                   FLEET_PULSE_ESCALATION_THRESHOLD=threshold,
                   FLEET_EVENT_EMIT_TIMEOUT_S="120", scratch_plane_env=scratch_plane_env)
        assert r.returncode == 0, r.stderr[-2000:]
        return sorted(_pages(capture)[n:])

    def alert(kind, fleet):
        return f"FLEET ALERT: {kind} on 1 bots (w1). Check {fleet} fleet health immediately."

    got = [sweep(F), sweep(g, threshold="9"), sweep(F), sweep(g)]
    assert got == [
        # f's two bursts, as one message: a sweep sends every cause over its threshold
        # together, each still debounced by its own marker (#2243)
        # Both of f's published sessions are absent. Only its worker lost the bridge.
        ["FLEET ALERT: session_missing on 2 bots (w1 w2); bridge_down on 1 bots (w1). "
         f"Check {F} fleet health immediately."],
        [],                  # g below threshold for every type: clears ONLY its own markers...
        [],                  # ...so f's are still inside their window
        [alert("session_missing", g)],   # and g's own burst is not silenced by f's marker
    ], got
    pulse = root / "state" / "pulse"
    for fleet in (F, g):
        assert (pulse / f"{fleet}.pulse-summary.txt").read_text().startswith(f"Fleet pulse: {fleet} ")
    assert not list(pulse.glob("escalation_*")) and not (pulse / "pulse-summary.txt").exists()

    # one outage, both fleets: the plane made unopenable (a directory), so all three readers refuse
    for p in (root / "state" / "plane").glob("plane.db*"):
        p.unlink()
    (root / "state" / "plane" / "plane.db").mkdir()
    for fleet in (F, g):
        paged = sweep(fleet, serve=False)
        for reader in ("overdue reader", "escalated-task reader", "events reader"):
            assert any(f"the {reader} for {fleet} is UNREACHABLE" in x for x in paged), (fleet, reader, paged)
