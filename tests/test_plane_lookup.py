"""The cutover's first door: the plane answered by legacy task id.

Pins: found (latest by ingest order, assignee filtered case-insensitively);
not-found is rc 0 + empty stdout + a stderr note (a stamped id is not
proof the row exists, so callers keep their legacy fallback); unreachable
is rc 3; and the plane semantics the wiring buys — a `superseded` task
event makes the retired assignment TERMINAL, so it leaves the open set
(the 14-of-189 class the JSONL door already dropped). The reader remains for stored historical rows.
"""

from __future__ import annotations

from tests.plane_setup import initialize_plane

import runpy
import subprocess
import sys
from pathlib import Path

from claudlobby.plane.db import connect, db_path
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.ids import ID_PATTERNS, derive_session_uid
from tests.plane_fixtures import (_checkin_triggered, _receipt, _receipt_history, _report,
                                  _report_to, _reports_acked, open_assignment_ids, plane_root)

REPO = Path(__file__).resolve().parent.parent
LOOKUP = REPO / "claudlobby/_runtime_scripts" / "plane-lookup.py"
F = "f"


def _root(tmp_path):
    return plane_root(tmp_path)


def _dispatch(root, n, task_id, bot="w1"):
    wi, asg, msg = f"wi_{n:0>32}", f"asg_{n:0>32}", f"msg_{n:0>32}"
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "dispatch-task", "fleet": F,
         "source_ref": f"dispatch-log:{task_id}",
         "payload": {"work_item_id": wi, "title": "t", "created_by": f"bot:{F}/mgr",
                     "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": "dispatch-task", "fleet": F,
         "source_ref": f"dispatch-log:{task_id}",
         "payload": {"assignment_id": asg, "work_item_id": wi,
                     "assignee": f"bot:{F}/{bot}", "assigned_by": f"bot:{F}/mgr",
                     "dispatch_msg_id": msg}}])
    return wi, asg, msg


def _run(root, *args):
    return subprocess.run([sys.executable, str(LOOKUP), "--root", str(root), *args],
                          capture_output=True, text=True, timeout=60)


def test_found_prints_ids_latest_first_and_filters_assignee(tmp_path):
    root = _root(tmp_path)
    _dispatch(root, "a", "t-1-aaaa", bot="w1")
    wi, asg, msg = _dispatch(root, "b", "t-1-aaaa", bot="w1")   # a redispatch: latest wins
    r = _run(root, "--task-id", "t-1-aaaa", "--assignee", f"bot:{F}/W1")  # case-insensitive
    assert r.returncode == 0 and r.stdout.split() == [wi, asg, msg]
    miss = _run(root, "--task-id", "t-1-aaaa", "--assignee", f"bot:{F}/other")
    assert miss.returncode == 0 and miss.stdout == "" and "not found" in miss.stderr
    _, peer_asg, _ = _dispatch(root, "c", "t-1-aaaa", bot="w2")
    scoped = _run(root, "--task-id", "t-1-aaaa", "--all-open",
                  "--assignee", f"bot:{F}/W2")
    assert scoped.returncode == 0
    assert [line.split()[1] for line in scoped.stdout.splitlines()] == [peer_asg]


def test_two_field_output_for_assignment_without_dispatch_message(tmp_path):
    root = _root(tmp_path)
    wi, asg = f"wi_{'c':0>32}", f"asg_{'c':0>32}"
    initialize_plane(root)
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "historical-fixture", "fleet": F,
         "source_ref": "dispatch-log:t-2-cccc",
         "payload": {"work_item_id": wi, "title": "t", "created_by": f"bot:{F}/mgr",
                     "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": "historical-fixture", "fleet": F,
         "source_ref": "dispatch-log:t-2-cccc",
         "payload": {"assignment_id": asg, "work_item_id": wi,
                     "assignee": f"bot:{F}/w1", "assigned_by": f"bot:{F}/mgr"}}])
    out = _run(root, "--task-id", "t-2-cccc")
    assert out.returncode == 0 and out.stdout.split() == [wi, asg]


def test_empty_root_is_unreachable_not_a_relative_path(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _dispatch(root, "a", "t-1-aaaa")
    monkeypatch.chdir(root)           # a db sits exactly where "" would resolve
    r = _run("", "--task-id", "t-1-aaaa")
    assert r.returncode == 3 and r.stdout == "" and "unreachable" in r.stderr


def test_assignee_filter_fails_closed_without_a_registry_alias(tmp_path):
    root = _root(tmp_path)
    _dispatch(root, "a", "t-1-aaaa")
    conn = connect(db_path(root))
    try:
        conn.execute("UPDATE assignments SET assignee_uid = 'actor_' || substr(hex(randomblob(16)),1,32)")
        conn.commit()
    finally:
        conn.close()
    r = _run(root, "--task-id", "t-1-aaaa", "--assignee", f"bot:{F}/w1")
    assert r.returncode == 0 and r.stdout == "" and "not found" in r.stderr


def test_not_found_is_empty_rc0_and_unreachable_is_rc3(tmp_path):
    root = _root(tmp_path)
    _dispatch(root, "a", "t-1-aaaa")
    nf = _run(root, "--task-id", "t-9-zzzz")
    assert nf.returncode == 0 and nf.stdout == "" and "legacy fallback" in nf.stderr
    un = _run(tmp_path / "nope", "--task-id", "t-1-aaaa")
    assert un.returncode == 3 and un.stdout == "" and "unreachable" in un.stderr


def test_by_assignment_returns_open_only_unless_any_state(tmp_path):
    """#1492: `--by-assignment <asg>` names the row only while it is OPEN — task-act
    resolves an OPEN row through it — and `--any-state` also names a CLOSED row so the
    refusal can still print its `sha:` key. Pins the `open_only` flag: inverting it
    makes task-act's refusal blind to a closed row and its act reach for one."""
    root = _root(tmp_path)
    wi_o, asg_o, _ = _dispatch(root, "a", "sha:" + "a" * 32)   # stays OPEN
    wi_c, asg_c, _ = _dispatch(root, "c", "sha:" + "b" * 32)   # closed below
    emit_batch(root, [{"event_type": "task", "emitter": "report-back", "fleet": F,
                       "source_ref": "dispatch-log:sha:" + "b" * 32,
                       "payload": {"work_item_id": wi_c, "assignment_id": asg_c,
                                   "event": "completed", "actor": f"bot:{F}/w1"}}])
    # OPEN: named with or without --any-state
    assert _run(root, "--by-assignment", asg_o).stdout.split()[:2] == [wi_o, asg_o]
    assert _run(root, "--by-assignment", asg_o, "--any-state").stdout.split()[:2] == [wi_o, asg_o]
    # CLOSED: EMPTY without --any-state (open_only), named WITH it
    assert _run(root, "--by-assignment", asg_c).stdout.strip() == ""
    assert _run(root, "--by-assignment", asg_c, "--any-state").stdout.split()[:2] == [wi_c, asg_c]


def test_superseded_event_makes_the_old_assignment_terminal(tmp_path):
    """What --supersedes now buys: the retired assignment leaves the open set."""
    root = _root(tmp_path)
    wi1, asg1, _ = _dispatch(root, "a", "t-1-aaaa")
    wi2, asg2, _ = _dispatch(root, "b", "t-2-bbbb")
    emit_batch(root, [{"event_type": "task", "emitter": "dispatch-task", "fleet": F,
                       "source_ref": "dispatch-log:t-2-bbbb",
                       "payload": {"work_item_id": wi1, "assignment_id": asg1,
                                   "event": "superseded", "successor_id": asg2}}])
    assert open_assignment_ids(root) == [asg2]


def test_the_cutover_modes_are_gone(tmp_path):
    """F18 closure R3: `--declared` / `--retired` / `--door` are not grammar any
    more — a stale caller hears a usage error, never an empty instant."""
    r = _run(tmp_path, "--declared", "events", "--fleet", "f")
    assert r.returncode == 2 and "unrecognized arguments" in r.stderr, (r.returncode, r.stderr)
    r = _run(tmp_path, "--retired", "--fleet", "f")
    assert r.returncode == 2, (r.returncode, r.stderr)


# --- `--checkin-early` (#2842): the reports that bring a manager's check-in
# beat before its minimum gap. Run as manager-checkin.sh runs it, under
# `python3 -S -E`, so the report codec is loaded from the selected package.

MGR = "mgr"


def _early(root, *args, bot=MGR, fleet=F):
    flags = ["--fleet", fleet] + (["--bot", bot] if bot else [])
    return subprocess.run([sys.executable, "-S", "-E", str(LOOKUP), "--root", str(root),
                           "--checkin-early", *flags, *args],
                          capture_output=True, text=True, timeout=60)


def test_checkin_early_names_each_unacked_report_whose_notice_has_no_receipt(tmp_path):
    root = _root(tmp_path)
    _receipt_history(root)
    _checkin_triggered(root, "2026-11-22T12:00:00Z")
    wi, asg, _ = _dispatch(root, "a", "t-1-aaaa")
    linked = _report(root, wi, asg, "2026-11-22T12:15:35+00:00")      # assignment complete
    unlinked = _report_to(root, 1, "2026-11-22T12:16:00+00:00")        # fleet reports submit
    seen = _report_to(root, 2, "2026-11-22T12:20:00+00:00")
    _receipt(root, seen)
    r = _early(root)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [linked, unlinked]


def test_a_checkin_after_the_report_clears_it_and_a_later_report_counts_on_its_own(tmp_path):
    root = _root(tmp_path)
    _receipt_history(root)
    _checkin_triggered(root, "2026-11-22T12:00:00Z")
    first = _report_to(root, 1, "2026-11-22T12:15:35+00:00")
    assert _early(root).stdout.split() == [first]
    _checkin_triggered(root, "2026-11-22T12:30:00Z")              # the trigger the early beat records
    r = _early(root)
    assert r.returncode == 0 and r.stdout == "", (r.stdout, r.stderr)
    second = _report_to(root, 2, "2026-11-22T12:40:00+00:00")
    assert _early(root).stdout.split() == [second]


def test_an_acked_report_a_progress_note_or_a_report_to_another_bot_never_counts(tmp_path):
    root = _root(tmp_path)
    _receipt_history(root)
    _checkin_triggered(root, "2026-11-22T12:00:00Z")
    acked = _report_to(root, 1, "2026-11-22T12:05:00+00:00")
    _reports_acked(root, acked)
    _report_to(root, 2, "2026-11-22T12:10:00+00:00", status="progress")
    # lead has a receipt history of its own, so only the recipient rule keeps its report out
    _receipt_history(root, dest="lead", msg="msg_" + "e" * 32)
    _report_to(root, 3, "2026-11-22T12:12:00+00:00", to="lead")
    r = _early(root)
    assert r.returncode == 0 and r.stdout == "", (r.stdout, r.stderr)
    later = _report_to(root, 4, "2026-11-22T12:14:00+00:00")
    assert _early(root).stdout.split() == [later]      # the ack covers only what it reached


def test_with_no_receipt_ever_recorded_for_the_manager_a_missing_one_proves_nothing(tmp_path):
    root = _root(tmp_path)
    _checkin_triggered(root, "2026-11-22T12:00:00Z")
    _report_to(root, 1, "2026-11-22T12:15:35+00:00")
    r = _early(root)
    assert r.returncode == 0 and r.stdout == "", r.stdout
    assert "no receipt has ever been recorded for 'mgr'" in r.stderr
    assert "proves nothing" in r.stderr


def test_checkin_early_needs_fleet_and_bot_and_a_fleet_the_plane_never_saw_is_unreachable(tmp_path):
    root = _root(tmp_path)
    _receipt_history(root)
    usage = _early(root, bot=None)
    assert usage.returncode == 2 and "--checkin-early needs --fleet and --bot" in usage.stderr
    stranger = _early(root, fleet="nosuchfleet")
    assert stranger.returncode == 3 and stranger.stdout == "", stranger.stderr
    assert "unreachable" in stranger.stderr


# --- `--checkin-quiet`: whether nothing a manager's check-in reads changed
# since its last beat, so the beat may skip the model call. Each scene stamps
# the beat NOW, after its setup rows were ingested, as a live beat is: the
# watermark is the last ledger row ingested at or before the beat's stamp.

def _quiet(root, *args, bot=MGR, fleet=F, max_quiet_s="21600"):
    flags = ["--fleet", fleet] + (["--bot", bot] if bot else [])
    if max_quiet_s is not None:
        flags += ["--max-quiet-s", max_quiet_s]
    return subprocess.run([sys.executable, "-S", "-E", str(LOOKUP), "--root", str(root),
                           "--checkin-quiet", *flags, *args],
                          capture_output=True, text=True, timeout=60)


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _quiet_scene(root) -> tuple[str, str]:
    """mgr has handled a report, then a beat fired and its check-in recorded a
    decision. Returns the beat's stamp and the decision's id."""
    from tests.plane_fixtures import _checkin_decision
    _receipt_history(root)
    _report_to(root, 1, _now())
    at = _now()
    _checkin_triggered(root, at)
    return at, _checkin_decision(root, 1)


def _verdict(r) -> list[str]:
    assert r.returncode == 0, (r.returncode, r.stderr)
    return r.stdout.rstrip("\n").split("\t")


def test_checkin_quiet_is_unchanged_when_nothing_landed_after_the_beat(tmp_path):
    from tests.plane_fixtures import _fleet_event
    root = _root(tmp_path)
    at, ck = _quiet_scene(root)
    assert _verdict(_quiet(root)) == ["unchanged", at, ck]
    # what never counts: the beat's own rows, a notice, a heartbeat-class row,
    # the manager's own message, the manager's own receipt of a message
    _fleet_event(root, "checkin_skipped", bot=MGR)
    emit_batch(root, [{"event_type": "communication", "emitter": "t", "fleet": F,
                       "payload": {"msg_id": "msg_" + "f" * 32, "sender": f"bot:{F}/{MGR}",
                                   "recipient": "human:operator", "message_class": "chat",
                                   "body": "an ask"}}])
    assert _verdict(_quiet(root)) == ["unchanged", at, ck]


def test_checkin_quiet_names_what_changed_after_the_beat(tmp_path):
    from tests.plane_fixtures import _fleet_event
    cases = {
        "messages": lambda root: _report_to(root, 2, _now()),
        "tasks": lambda root: _dispatch(root, "a", "t-9-aaaa"),
        "alerts": lambda root: _fleet_event(root, "activity_stuck"),
        "messages-from-a-person": lambda root: emit_batch(root, [{
            "event_type": "communication", "emitter": "t", "fleet": F,
            "payload": {"msg_id": "msg_" + "c" * 32, "sender": "human:operator",
                        "recipient": f"bot:{F}/{MGR}", "recipient_raw": MGR,
                        "message_class": "chat", "body": "any news?"}}]),
    }
    for name, land in cases.items():
        root = _root(tmp_path / name)
        _quiet_scene(root)
        land(root)
        verdict = _verdict(_quiet(root))
        assert verdict[0] == "changed", (name, verdict)
        assert verdict[1] == name.split("-")[0], (name, verdict)
        assert int(verdict[2]) >= 1, (name, verdict)


def test_checkin_quiet_sees_each_arm_alone(tmp_path):
    """Each read of the gate, landed with nothing else after the beat, names
    itself, so a read dropped from the gate fails here instead of skipping a
    change until the ceiling. The work item and workstream exist before the
    beat, so an assignment or a workstream step lands on its own."""
    from claudlobby.plane.fleet_events import fleet_event_request
    from tests.plane_fixtures import _checkin_decision
    wi, ws = "wi_" + "a" * 32, "ws-quiet"

    def comm(msg, fleet, sender, recipient):
        return {"event_type": "communication", "emitter": "t", "fleet": fleet,
                "payload": {"msg_id": msg, "sender": sender, "recipient": recipient,
                            "recipient_raw": recipient.rsplit("/", 1)[-1],
                            "message_class": "report", "body": "r"}}

    cases = {
        "assignments": [{"event_type": "assignment", "emitter": "t", "fleet": F,
                         "payload": {"assignment_id": "asg_" + "b" * 32, "work_item_id": wi,
                                     "assignee": f"bot:{F}/w1", "assigned_by": f"bot:{F}/{MGR}"}}],
        "workstream_events": [{"event_type": "workstream_event", "emitter": "t", "fleet": F,
                               "source_ref": f"workstreams:{ws}",
                               "payload": {"workstream_id": ws, "event": "progressed",
                                           "actor": f"bot:{F}/w1", "next_step": "ship"}}],
        # `fleet resume`: a notice about the fleet, counted by its name (#2065)
        "resumed": [fleet_event_request(
            "fleet_resumed", fleet=F, subject_kind="fleet", subject=F, source="fleet-pause",
            key="req-resume", data={"by": "operator", "reason": "r", "request_id": "req-resume",
                                    "paused_since": "2026-12-25T14:00:00Z", "paused_by": "operator"})],
        # a worker on another fleet reporting to this fleet's manager: the
        # row's fleet is the sender's, so only the recipient arm sees it
        "messages-from-another-fleet": [comm("msg_" + "9" * 32, "g", "bot:g/w9", f"bot:{F}/{MGR}")],
    }
    for name, events in cases.items():
        root = _root(tmp_path / name)
        _receipt_history(root)
        emit_batch(root, [
            {"event_type": "work_item", "emitter": "t", "fleet": F,
             "payload": {"work_item_id": wi, "title": "t", "created_by": f"bot:{F}/{MGR}",
                         "workstream_id": ws}},
            {"event_type": "workstream", "emitter": "t", "fleet": F, "source_ref": f"workstreams:{ws}",
             "payload": {"workstream_id": ws, "title": "q", "opened_by": f"bot:{F}/{MGR}",
                         "owner": f"bot:{F}/{MGR}", "goal": "g"}}])
        _checkin_triggered(root, _now())
        _checkin_decision(root, 1)
        assert _verdict(_quiet(root))[0] == "unchanged", name
        emit_batch(root, events)
        assert _verdict(_quiet(root)) == ["changed", name.split("-")[0], "1"], name
    # the same message on another fleet's room, to another fleet's bot, is not
    # this manager's
    root = _root(tmp_path / "elsewhere")
    _quiet_scene(root)
    emit_batch(root, [comm("msg_" + "8" * 32, "g", "bot:g/w9", "bot:g/lead")])
    assert _verdict(_quiet(root))[0] == "unchanged"


def test_checkin_quiet_counts_a_task_event_after_the_beat(tmp_path):
    from tests.plane_fixtures import _checkin_decision
    root = _root(tmp_path)
    wi, asg, _ = _dispatch(root, "a", "t-1-aaaa")
    _checkin_triggered(root, _now())
    _checkin_decision(root, 1)
    assert _verdict(_quiet(root))[0] == "unchanged"
    _report(root, wi, asg, _now())               # the worker's completion: task event + report
    assert _verdict(_quiet(root))[:2] == ["changed", "task_events"]


def test_checkin_quiet_fires_with_no_beat_no_decision_or_an_old_beat(tmp_path):
    from datetime import datetime, timedelta, timezone
    from tests.plane_fixtures import _checkin_decision
    root = _root(tmp_path)
    _receipt_history(root)
    assert _verdict(_quiet(root)) == ["changed", "no_trigger", "-"]
    _checkin_triggered(root, _now())
    assert _verdict(_quiet(root)) == ["changed", "unrecorded", "-"]
    _checkin_decision(root, 1, bot="lead")       # another manager's decision is not this one's
    assert _verdict(_quiet(root)) == ["changed", "unrecorded", "-"]
    _checkin_decision(root, 2)
    assert _verdict(_quiet(root))[0] == "unchanged"
    old = _root(tmp_path / "old")
    _receipt_history(old)
    _checkin_triggered(old, (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat())
    _checkin_decision(old, 3)
    verdict = _verdict(_quiet(old))
    assert verdict[:2] == ["changed", "ceiling"] and verdict[2].endswith("s")
    assert int(verdict[2][:-1]) >= 7 * 3600
    # the same beat under a ceiling above its age is judged on what changed
    assert _verdict(_quiet(old, max_quiet_s="86400"))[:2] == ["changed", "messages"]


def test_a_beat_that_reached_the_plane_late_still_counts_what_landed_before_it(tmp_path):
    """A trigger staged through an outage is ingested after rows that landed
    after its stamp: the ledger walk, not the trigger's own row, is the mark."""
    from datetime import datetime, timedelta, timezone
    from tests.plane_fixtures import _checkin_decision
    root = _root(tmp_path)
    _receipt_history(root)
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    _report_to(root, 1, _now())                 # landed after the stamp, before the trigger
    _checkin_triggered(root, stamp)
    _checkin_decision(root, 1)
    assert _verdict(_quiet(root))[:2] == ["changed", "messages"]


def test_checkin_quiet_needs_its_flags_and_a_fleet_the_plane_never_saw_is_unreachable(tmp_path):
    root = _root(tmp_path)
    _receipt_history(root)
    for kwargs in ({"bot": None}, {"max_quiet_s": None}, {"max_quiet_s": "0"}):
        usage = _quiet(root, **kwargs)
        assert usage.returncode == 2 and "--checkin-quiet needs" in usage.stderr, kwargs
    stranger = _quiet(root, fleet="nosuchfleet")
    assert stranger.returncode == 3 and stranger.stdout == "", stranger.stderr


def test_session_pattern_matches_the_plane_contract():
    assert runpy.run_path(str(LOOKUP))["SESSION_UID"].pattern == ID_PATTERNS["session"]


def test_assignment_session_uses_latest_attributed_task_event(tmp_path):
    root = _root(tmp_path)
    wi, asg, msg = _dispatch(root, "a", "session-history")
    before = _run(root, "--by-assignment", asg)
    assert before.returncode == 0
    assert before.stdout.split() == [wi, asg, msg, "bot:f/w1", F, "dispatch-log:session-history", "-"]

    first, second = map(derive_session_uid, ("first", "second"))
    for event, session in (("accepted", first), ("progress", second), ("nudged", None)):
        emit_batch(root, [{"event_type": "task", "emitter": "session-canary", "fleet": F,
                           "payload": {"work_item_id": wi, "assignment_id": asg,
                                       "event": event, "session_uid": session}}])
        row = _run(root, "--by-assignment", asg, "--any-state")
        assert row.returncode == 0
        assert row.stdout.split() == before.stdout.split()[:-1] + [session or second]


def test_assignment_trace_includes_out_of_scope_events_in_the_raw_history(tmp_path):
    root = _root(tmp_path)
    wi, asg, _ = _dispatch(root, "a", "session-history")
    for fleet in (F, "other"):
        uid = derive_session_uid(f"recorded-{fleet}")
        emit_batch(root, [{"event_type": "task", "emitter": "session-canary", "fleet": fleet,
                           "payload": {"work_item_id": wi, "assignment_id": asg,
                                       "event": "progress", "session_uid": uid}}])
        row = _run(root, "--by-assignment", asg, "--any-state")
        assert row.returncode == 0
        assert row.stdout.split()[-1] == uid


def test_session_lists_only_its_own_facts_in_ledger_order(tmp_path):
    root = _root(tmp_path)
    wi, asg, _ = _dispatch(root, "a", "session-target")
    first = derive_session_uid("shared")
    other = derive_session_uid("shared", "codex")
    expected = []
    for i, session in enumerate((first, other, None)):
        msg = f"msg_{i:032x}"
        at = f"2026-09-28T00:00:0{i}+00:00"
        emit_batch(root, [
            {"event_type": "communication", "emitter": "session-canary", "fleet": F, "occurred_at": at,
             "payload": {"msg_id": msg, "sender": f"bot:{F}/w1", "recipient": f"bot:{F}/mgr",
                         "body": "private test body", "message_class": "report", "sender_session_uid": session}},
            {"event_type": "task", "emitter": "session-canary", "fleet": F, "occurred_at": at,
             "payload": {"work_item_id": wi, "assignment_id": asg, "event": "progress", "session_uid": session}},
        ])
        if session == first:
            expected = [f"message {msg} bot:{F}/mgr {at}", f"task {wi} {asg} progress {at}"]
    out = _run(root, "--session", first)
    assert out.returncode == 0 and not out.stderr
    assert out.stdout.splitlines() == expected


def test_session_lookup_uses_the_literal_root(tmp_path):
    uid = derive_session_uid("shared")
    roots = {}
    for n, name in enumerate(("floor one", "floor%20one"), 1):
        root = _root(tmp_path / name)
        wi, asg, _ = _dispatch(root, n, "session-root")
        emit_batch(root, [{"event_type": "task", "emitter": "session-canary", "fleet": F,
                           "payload": {"work_item_id": wi, "assignment_id": asg,
                                       "event": "accepted", "session_uid": uid}}])
        roots[root] = (wi, asg)

    for root, (wi, asg) in roots.items():
        result = _run(root, "--session", uid)
        assert result.returncode == 0, result.stderr
        assert result.stdout.split()[:4] == ["task", wi, asg, "accepted"]


def test_session_encodes_each_recipient_in_one_field(tmp_path):
    root = plane_root(tmp_path, initialize=True)
    uid = derive_session_uid("sender", "codex")
    at = "2026-09-28T00:00:00+00:00"
    recipients = [
        ("human:one two\nthree\t%0A\x1b", "human:one%20two%0Athree%09%250A%1B"),
        ("human:a\u2028b", "human:a%E2%80%A8b"),
        (None, "-"), ("-", "%2D"), ("", '""'),
    ]
    expected = []
    for i, (alias, field) in enumerate(recipients):
        msg = f"msg_{i:032x}"
        emit_batch(root, [
            {"event_type": "communication", "emitter": "session-canary", "fleet": F, "occurred_at": at,
             "payload": {"msg_id": msg, "sender": f"bot:{F}/w1", "recipient": alias,
                         "message_class": "report", "sender_session_uid": uid}},
        ])
        expected.append(f"message {msg} {field} {at}")
    out = _run(root, "--session", uid)
    assert out.returncode == 0 and not out.stderr
    assert out.stdout.splitlines() == expected


def test_session_rejects_overwritten_selectors(tmp_path):
    root = plane_root(tmp_path, initialize=True)
    first, second = derive_session_uid("one"), derive_session_uid("two")
    for result in (
        _run("", "--session", "raw-id", "--session", second),
        _run(root, "--session", first, f"--session={second}"),
        _run(root, "--session", first, "--session", first),
        _run("", "--root", str(root), "--session", first),
    ):
        assert result.returncode == 2 and not result.stdout
    # Other modes still use the last specified root.
    assert _run("", "--root", str(root), "--task-id", "missing").returncode == 0


def test_session_errors_take_precedence_over_empty_root():
    uid = derive_session_uid("missing")
    invalid = _run("", "--session", "raw-id")
    assert invalid.returncode == 2 and "derive_session_uid" in invalid.stderr
    conflict = _run("", "--session", uid, "--lease-days", "14")
    assert conflict.returncode == 2 and "--session takes only" in conflict.stderr
    valid = _run("", "--session", uid)
    assert valid.returncode == 3 and "unreachable" in valid.stderr


def test_session_lookup_distinguishes_bad_input_missing_facts_and_unavailable_plane(tmp_path):
    root = _root(tmp_path)
    _dispatch(root, "b", "session-absent")
    uid = derive_session_uid("missing")
    missing = _run(root, "--session", uid)
    assert missing.returncode == 0 and not missing.stdout and "no task events" in missing.stderr
    for invalid in ("", "raw-id", uid.upper(), uid + "a"):
        result = _run(root, "--session", invalid)
        assert result.returncode == 2 and "derive_session_uid" in result.stderr
    assert _run(root, "--session", uid, "--fleet", F).returncode == 2
    assert _run(root, "--session", uid, "--lease-days", "14").returncode == 2
    absent = _run(tmp_path / "absent", "--session", uid)
    assert absent.returncode == 3 and "unreachable" in absent.stderr
