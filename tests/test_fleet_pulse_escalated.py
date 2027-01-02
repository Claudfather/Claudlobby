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
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks, task_questions as questions
from claudlobby.plane.emit_api import emit_batch
from claudlobby.request_receipts import locked_request
from claudlobby.task_queries import list_task_escalations
from claudlobby.task_state import TASK_EMITTER, read_tasks
from tests.plane_fixtures import F, REPO, _live_dispatch, _paths, plane_root
from tests.test_plane_events_door import _serving
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_questions import Asked, _without_fields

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


# --- a question a person answered, or that was taken back -----------------------


def _ask(asked, question):
    tasks.escalate(asked.worker, str(uuid4()), asked.task.task_id, question=question)
    return list_task_escalations(asked.conn, fleet_uid=asked.lead.fleet_uid).items[-1].event_id


def _rows(root, fleet="example"):
    """The escalated read as the pulse starts it: no site packages, so an import from outside the standard
    library fails here. Returns each row's columns."""
    r = subprocess.run([sys.executable, "-S", "-E", str(LIB / "plane-lookup.py"), "--root", str(root),
                        "--escalated", "--fleet", fleet], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    rows = [line.split("\t") for line in r.stdout.splitlines()]
    assert all(len(row) == 7 and row[4] in ("0", "1") and row[5] for row in rows), rows
    return rows


def _reader(root, fleet="example"):
    """{question ID: whether it waits}"""
    return {row[0]: row[4] == "1" for row in _rows(root, fleet)}


def _inbox_waits(asked):
    """The inbox's own answer to what waits."""
    found, _unread = questions.waiting_questions(
        asked.conn, read_tasks(asked.conn, fleet_uid=asked.lead.fleet_uid), root=asked.lead.root)
    return {item.event_id for item in found}


def _damage(asked, what, question_id, request_id):
    if what == "receipt":
        _without_fields(asked.receipt(request_id))
    else:
        detail = "[" * 100_000 if what == "nested" else "{"  # nested: too deep for the parser
        asked.conn.execute("DROP TRIGGER IF EXISTS events_no_update")
        asked.conn.execute("UPDATE events SET detail=? WHERE emitter=? AND source_ref=?",
                           (detail, questions.EMITTER, "question:" + question_id))


def test_the_reader_says_which_questions_still_wait(estate):  # noqa: F811
    # The answers below are proven at the call, so an import of pydantic on that way, at load or at the call,
    # fails here. That rests on the reader's interpreter not finding it:
    probe = subprocess.run([sys.executable, "-S", "-E", "-c", "import pydantic"], capture_output=True, text=True)
    assert "ModuleNotFoundError" in probe.stderr, probe.stderr[-500:]
    asked = Asked(*estate)
    root = asked.lead.root
    second = _ask(asked, "Open on Mondays?")
    assert _reader(root) == {asked.id: True, second: True}
    asked.answer()
    assert _reader(root) == {asked.id: False, second: True}
    questions.withdraw_question(asked.worker, str(uuid4()), second)
    assert _reader(root) == {asked.id: False, second: False}
    # A raise with no question record behind it waits, as it did.
    older = _act(root, asked.task.task_id, asked.task.assignment_id, "escalated", "2026-10-11T00:00:00Z",
                 fleet="example", emitter=TASK_EMITTER, by="mgr", question="q", stays=True)
    assert _reader(root) == {asked.id: False, second: False, older: True}
    assert {key for key, waits in _reader(root).items() if waits} == _inbox_waits(asked)
    tasks.withdraw(asked.lead, str(uuid4()), asked.task.task_id, reason="Not needed.")
    assert _reader(root) == {}, "a closed task is listed no more, as before"


@pytest.mark.parametrize("damage", ["receipt", "record", "nested"])
def test_a_question_that_cannot_be_read_waits_and_leaves_the_others_alone(estate, damage):  # noqa: F811
    asked = Asked(*estate)
    second = _ask(asked, "Open on Mondays?")
    request_id = asked.answer().question.end.request_id
    questions.answer_question(asked.human, str(uuid4()), second, text="No.", keep_words=True)
    assert _reader(asked.lead.root) == {asked.id: False, second: False}
    _damage(asked, damage, asked.id, request_id)
    assert _reader(asked.lead.root) == {asked.id: True, second: False}
    assert _inbox_waits(asked) == {asked.id}


def _break(asked, task_id):
    """A record of another team in the history of ``task_id``, which no reader can place."""
    _act(asked.lead.root, task_id, None, "nudged", "2026-10-11T00:00:00Z", fleet="elsewhere")
    assert task_id in {issue.task_id for issue in read_tasks(
        asked.conn, fleet_uid=asked.lead.fleet_uid).blockers}  # the read of the whole team names it


def test_a_broken_history_counts_only_in_a_task_that_was_raised(estate):  # noqa: F811
    asked = Asked(*estate)
    root = asked.lead.root
    _break(asked, tasks.admit(asked.lead, str(uuid4()), title="Nobody raised this one").task_id)
    assert _reader(root) == {asked.id: True}

    _break(asked, asked.task.task_id)

    r = subprocess.run([sys.executable, "-S", "-E", str(LIB / "plane-lookup.py"), "--root", str(root),
                        "--escalated", "--fleet", "example"], capture_output=True, text=True, timeout=60)
    assert (r.returncode, r.stdout) == (3, "") and "unreachable, not empty" in r.stderr


def _files(root):
    """Every file under ``root``, with what a write would change. SQLite's shared-memory file is its own."""
    return {str(path): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in Path(root).rglob("*") if path.is_file() and not path.name.endswith("-shm")}


def test_the_reader_takes_no_lock_waits_for_none_and_writes_no_file(estate):  # noqa: F811
    asked = Asked(*estate)
    second = _ask(asked, "Open on Mondays?")
    request_id = str(uuid4())
    asked.answer(request_id=request_id)
    root, fleet = asked.lead.root, asked.lead.fleet_uid
    # Every lock a write of these would hold.
    with locked_request(root, fleet, asked.request_id) as ask_store, locked_request(root, fleet, request_id):
        with tasks._locked_task(ask_store, asked.task.task_id):
            before = _files(root)
            assert _reader(root) == {asked.id: False, second: True}
            assert _files(root) == before


def _question_scene(tmp_path, estate, **ask):
    """The estate with a proven question, three bot folders for the pulse, and a sender that records each page
    and refuses while ``tmp_path/refuse`` is there."""
    asked = Asked(*estate, **ask)
    for bot in asked.lead.bots:
        home = asked.lead.root / "local/example/runtime/bots" / bot
        (home / "data").mkdir(parents=True, exist_ok=True)
        (home / "bot.conf").write_text(f"TMUX_SOCKET=esc-none-{bot}\n")
    (asked.lead.root / "tmux").mkdir()
    capture = tmp_path / "tg.log"
    libdir = _pulse_lib(tmp_path / "pulse", capture)
    (libdir / "tg-post.sh").write_text(
        f'#!/bin/bash\n[ -e "{tmp_path / "refuse"}" ] && exit 1\nprintf "%s\\n" "$1" >> "{capture}"\n')
    return asked, capture, libdir


def _tick(asked, libdir, scratch_plane_env):
    r = _pulse(asked.lead.root, libdir, fleet="example", scratch_plane_env=scratch_plane_env)
    assert r.returncode == 0, r.stderr[-2000:]
    return r


@needs_tmux
def test_a_question_ended_before_the_tick_pages_nobody(tmp_path, estate, *, scratch_plane_env):  # noqa: F811
    asked, capture, libdir = _question_scene(tmp_path, estate)
    taken_back = _ask(asked, "Open on Mondays?")
    asked.answer()
    questions.withdraw_question(asked.worker, str(uuid4()), taken_back)
    waiting = _ask(asked, "Open on holidays?")
    _tick(asked, libdir, scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1, _pages(capture)
    assert _seen(asked.lead.root, "example") == {waiting}


@needs_tmux
def test_a_broken_history_in_a_task_nobody_raised_hides_no_question(tmp_path, estate, *, scratch_plane_env):  # noqa: F811
    asked, capture, libdir = _question_scene(tmp_path, estate)
    _break(asked, tasks.admit(asked.lead, str(uuid4()), title="Nobody raised this one").task_id)
    _tick(asked, libdir, scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1, _pages(capture)
    assert not [page for page in _pages(capture) if "escalated-task reader" in page]
    assert _seen(asked.lead.root, "example") == {asked.id}


@needs_tmux
def test_each_question_pages_once_even_when_it_comes_back_into_view(tmp_path, estate, *, scratch_plane_env):  # noqa: F811
    asked, capture, libdir = _question_scene(tmp_path, estate)
    root = asked.lead.root
    (tmp_path / "refuse").write_text("")
    r = _tick(asked, libdir, scratch_plane_env)
    assert _escalation_pages(capture) == [] and _seen(root, "example") == set(), r.stderr[-1500:]
    (tmp_path / "refuse").unlink()
    _tick(asked, libdir, scratch_plane_env)  # a send that failed is tried again
    assert len(_escalation_pages(capture)) == 1 and _seen(root, "example") == {asked.id}, _pages(capture)

    request_id = asked.answer().question.end.request_id
    _tick(asked, libdir, scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1 and _seen(root, "example") == {asked.id}
    # Its answer can't be read for a while: it waits again, and was paged already.
    _damage(asked, "receipt", asked.id, request_id)
    assert _reader(root) == {asked.id: True}
    _tick(asked, libdir, scratch_plane_env)
    assert len(_escalation_pages(capture)) == 1, _pages(capture)

    later = _ask(asked, "Open on holidays?")
    _tick(asked, libdir, scratch_plane_env)
    assert len(_escalation_pages(capture)) == 2 and _seen(root, "example") == {asked.id, later}, _pages(capture)


# --- what a question offers to choose from ----------------------------------------------------------------

OFFERED = questions.question_choices(
    [["One page", "Everything at a glance: prices & hours."], ["Two pages"], ["Ask again/later", "50% is ready."]], 1)
#: The longest choices there can be, in signs that count as two each.
LONGEST = questions.question_choices([["\U0001f469" * 39 + str(number), "\U0001f469" * 120] for number in range(4)], 4)
MOST = 4096  # what one Telegram message holds


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def _first_words(asked):
    return f"NEEDS YOU (example): task {asked.task.task_id} escalated by bot:example/worker: "


def _page(asked, capture, libdir, scratch_plane_env):
    """The question's page of a tick, whole, as tg-post.sh got it. This scene has no native units, and the sweep
    pages that after it."""
    _tick(asked, libdir, scratch_plane_env)
    found = capture.read_text().split("\nFLEET ALERT: ")[0]
    assert found.startswith("NEEDS YOU") and found.count("NEEDS YOU") == 1, found
    return found.removesuffix("\n")


@needs_tmux
@pytest.mark.parametrize("choices, after", [
    ((), ""),
    (OFFERED, "\n1. One page (recommended): Everything at a glance: prices & hours.\n2. Two pages"
              "\n3. Ask again/later: 50% is ready."),
])
def test_the_page_has_what_the_question_offers_and_is_as_before_without(
        tmp_path, estate, choices, after, *, scratch_plane_env):  # noqa: F811
    asked, capture, libdir = _question_scene(tmp_path, estate, choices=choices)
    assert _page(asked, capture, libdir, scratch_plane_env) == _first_words(asked) + "Open on Sundays?" + after


@needs_tmux
def test_the_longest_page_fits_one_message_with_its_choices_whole(tmp_path, estate, *, scratch_plane_env):  # noqa: F811
    asked, capture, libdir = _question_scene(tmp_path, estate, choices=LONGEST, question="a" * 4096)
    page = _page(asked, capture, libdir, scratch_plane_env)
    first, *offered = page.split("\n")
    assert _units(page) == MOST - len(LONGEST), "a line break is counted as two, to be safe"
    assert first.startswith(_first_words(asked) + "aaaa") and first.endswith("a… (cut here, the question is longer)")
    assert offered == [f"{number}. {one.name}{' (recommended)' if one.recommended else ''}: {one.line}"
                       for number, one in enumerate(LONGEST, 1)]


def test_a_question_is_cut_only_where_its_page_would_not_fit(estate):  # noqa: F811
    asked = Asked(*estate, question="q")
    room = MOST - _units(_first_words(asked))
    for question in ("b" * room, "b" * (room + 1), "\U0001f469" * 1024):  # the last: 4096 bytes, counted as 2048
        _ask(asked, question)
    _first, fits, cut, signs = (row[6] for row in _rows(asked.lead.root))
    assert fits == "b" * room and signs == "\U0001f469" * 1024
    assert _units(cut) == room and cut.endswith("b… (cut here, the question is longer)")


def test_a_question_that_is_over_or_kept_no_words_lists_no_choices(estate):  # noqa: F811
    asked = Asked(*estate, choices=OFFERED)
    assert _rows(asked.lead.root)[0][5] != "-"
    asked.answer()
    (asked.lead.root / "state/plane/capture.json").write_text('{"*": "metadata"}')
    tasks.escalate(asked.worker, str(uuid4()), asked.task.task_id, question="Which one?", choices=OFFERED)
    assert [row[4:] for row in _rows(asked.lead.root)] == [["0", "-", "Open on Sundays?"], ["1", "-", ""]]
