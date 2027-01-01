"""Shared plane test scaffolding — one definition of the throwaway plane root
(three test files had the same four lines) and a read-only connection that
owns its close."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from claudlobby.plane.db import connect_ro, db_file
from claudlobby.plane.emit_api import emit_batch
from tests.plane_setup import initialize_plane


def plane_root(tmp_path: Path, *, capture: str = '{"*": "full"}', initialize: bool = False) -> Path:
    root = tmp_path / "root"
    (root / "state" / "plane").mkdir(parents=True)
    (root / "state" / "plane" / "capture.json").write_text(capture)
    if initialize:
        initialize_plane(root)
    return root


def open_assignment_ids(root: Path) -> list[str]:
    """The plane's open assignments by production's own definition of open."""
    from claudlobby.plane.queries import NON_TERMINAL_CLAUSE
    with ro(root) as conn:
        return sorted(r[0] for r in conn.execute(
            "SELECT a.assignment_id FROM assignments a WHERE" + NON_TERMINAL_CLAUSE))


@contextmanager
def ro(root: Path):
    conn = connect_ro(db_file(root))
    try:
        yield conn
    finally:
        conn.close()


# --- the cutover-era scaffolding every plane suite shares (moved here from the
# deleted shadow suite and the flip suite, F18 closure R2a) --------------------

import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

REPO = Path(__file__).resolve().parent.parent
F = "f"
NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
NOW_EPOCH = int(datetime(2026, 9, 2, 20, 0, tzinfo=timezone.utc).timestamp())


def _at(seconds: float) -> str:
    """The instant `seconds` from NOW_EPOCH, as a door stamps it."""
    return datetime.fromtimestamp(NOW_EPOCH + seconds, timezone.utc).isoformat()


# A plan step that walks: a scan, or a seek on the kind alone.
WALK = re.compile(r"^SCAN|\(kind=\?\)")


def plan_steps(conn, sql: str, params, aliases: str) -> list[str]:
    """The EXPLAIN QUERY PLAN steps on the tables aliased *aliases* (one letter each)."""
    plan = [r[-1] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    # "SEARCH t" on SQLite 3.36 and later, "SEARCH TABLE events AS t" before it
    return [d for d in plan if re.match(rf"(SEARCH|SCAN) (TABLE \w+ AS )?[{aliases}]\b", d)]
MATCHER = REPO / "claudlobby/_runtime_scripts" / "dispatch-overdue.py"
FLEET_YAML = ("fleet:\n  manager: w2\n  name: f\n  service_prefix: com.test\n  bots:\n"
              "    w1:\n      expertise: [software-engineering]\n"
              "    w2:\n      expertise: [software-engineering]\n")


def _paths(root):
    """An overlay root whose package is this checkout, so the matcher a door
    loads is the install's own script, never a copy. `bots:` nests under
    `fleet:` (a top-level `bots:` parses to zero bots, silently)."""
    from tests.package_fixtures import source_package
    from claudlobby.paths import Paths
    (root / "local" / F / "runtime").mkdir(parents=True, exist_ok=True)
    (root / "local" / F / "fleet.yaml").write_text(FLEET_YAML)
    return Paths(root=root, fleet_dir=root / "local" / F, package=source_package())


def _epoch(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _dispatch(root, n, task_id, ts, *, bot="w1", ledger=None):
    """One dispatch as the live door lands it (the importer suite's helper):
    work item + assignment + communication. *ledger* is accepted for the
    callers that still collect the legacy-shaped rows (the report and resolver
    suites write them for the readers R2b moves)."""
    row = _drow(ts, task_id, bot=bot)
    row["dispatched_at"] = _epoch(ts)
    deadline = datetime.fromtimestamp(row["expected_by"], timezone.utc).isoformat()
    wi, asg, msg = _live_dispatch(root, n, task_id, ts=ts, bot=bot, expected_by=deadline)
    row["plane_msg_id"], row["plane_work_item_id"], row["plane_assignment_id"] = msg, wi, asg
    if ledger is not None:
        ledger.append(row)
    return wi, asg


_REPORT_SEQ = [0]


def _report(root, wi, asg, ts, *, bot="w1", event="completed", extra=None, status=None,
            link_communication=True):
    """What the REAL report door lands for one report: the `report` communication
    and, when it resolved an assignment, the task event — both under one
    `report-back:<msg_id>` ref. (`event=None` = a report that resolved nothing;
    `link_communication=False` = a legacy report whose communication names no
    assignment beside its linked task event.)"""
    from claudlobby.plane.emit_api import emit_batch
    initialize_plane(root)
    _REPORT_SEQ[0] += 1
    msg = f"msg_{'e' * 24}{_REPORT_SEQ[0]:0>8x}"
    ref = f"report-back:{msg}"
    events = [{"event_type": "communication", "emitter": "report-back", "fleet": F,
               "source_ref": ref, "occurred_at": ts,
               "payload": {"msg_id": msg, "sender": f"bot:{F}/{bot}", "recipient": f"bot:{F}/mgr",
                           "recipient_raw": "mgr", "message_class": "report",
                           **({"work_item_id": wi, "assignment_id": asg} if event and link_communication else {}),
                           "body": "r"}}]
    if event:
        events.append({"event_type": "task", "emitter": "report-back", "fleet": F,
                       "source_ref": ref, "occurred_at": ts,
                       "payload": {"work_item_id": wi, "assignment_id": asg, "event": event,
                                   "actor": f"bot:{F}/{bot}", **(extra or {})}})
    elif status in ("completed", "failed", "blocked"):
        events.append({"event_type": "system", "emitter": "report-back", "fleet": F,
                       "source_ref": ref, "occurred_at": ts,
                       "payload": {"event": "report_status", "subject_kind": "actor",
                                   "subject": f"bot:{F}/{bot}", "data": {"status": status, "msg_id": msg}}})
    emit_batch(root, events)
    return msg


def _deadline_changed(root, wi, asg, deadline, *, ts):
    """What `assignment reschedule` records (#2469): a deadline_changed on the
    SAME assignment, its new deadline (None = open-ended), by the manager."""
    emit_batch(root, [{"event_type": "task", "emitter": "claudlobby.tasks.v1", "fleet": F,
                       "source_ref": f"request:deadline-{asg}-{ts}", "occurred_at": ts,
                       "payload": {"work_item_id": wi, "assignment_id": asg, "event": "deadline_changed",
                                   "actor": f"bot:{F}/mgr", "by": f"bot:{F}/mgr",
                                   "reason": "waits on the operator", "deadline": deadline}}])


def _complete(root, wi, asg, ts, task_id, reports=None, *, bot="w1"):
    _report(root, wi, asg, ts, bot=bot)
    if reports is not None:
        reports.append(_rrow(ts, task_id, "completed", bot=bot))


def _scene(tmp_path):
    """Two bots on the plane; w1 has one open and one completed task, w2 one
    open. Returns (root, paths, dispatch_rows, report_rows) — the two row
    lists are the legacy-shaped twins the old scene also wrote to files;
    no file is written any more."""
    root = plane_root(tmp_path)
    paths = _paths(root)
    d, r = [], []
    wi1, asg1 = _dispatch(root, "1", "t-1-aaaa", "2026-09-01T10:00:00Z", ledger=d)
    _complete(root, wi1, asg1, "2026-09-01T11:00:00Z", "t-1-aaaa", r)
    _dispatch(root, "2", "t-2-bbbb", "2026-09-02T10:00:00Z", ledger=d)
    _dispatch(root, "3", "t-3-cccc", "2026-09-02T12:00:00Z", bot="w2", ledger=d)
    return root, paths, d, r


def _env(root, **extra):
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDLOBBY_FLEET", "FLEET_NAME")}
    env.update({"CLAUDLOBBY_ROOT": str(root), "HOME": str(root / "home")})
    env.update(extra)
    return env


def _matcher(root, *args, **extra):
    return subprocess.run([sys.executable, str(MATCHER), *args], capture_output=True,
                          text=True, timeout=120, env=_env(root, **extra))


def _cli(root, *args, **extra):
    return subprocess.run([sys.executable, "-m", "claudlobby", "--root", str(root),
                           "--fleet", F, "plane", *args], capture_output=True, text=True,
                          timeout=180, env=_env(root, **extra))


def _stdlib_readers():
    spec = importlib.util.spec_from_file_location("pr", REPO / "claudlobby/_runtime_scripts" / "plane-readers.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- the legacy-shaped rows and the live dispatch (from the deleted parity suite) ---
# tests/test_plane_cutover_parity.py (25 tests: the parity door and the importer)
# went with `plane parity` / `plane import` in the F18 closure, R3 — there is
# no ledger left to compare or import. These four helpers were its exports;
# the suites that land a dispatch the way the live door does still ride them.

def _live_dispatch(root, n, task_id, *, ts, bot="w1", expected_by=None, fleet=None, ref=None,
                   title="t"):
    """A dispatch the LIVE door landed: three events, emitter dispatch-task.
    *expected_by* (ISO) mirrors the ledger row's deadline when a test needs
    the watchdog's question answered on both sides; *ref* overrides the
    source_ref (an id-less construct's ``dispatch-log:sha:<key>``); *title* is the
    work item's title, which the live door fills with the whole dispatch text."""
    initialize_plane(root)
    fl = fleet or F
    wi, asg, msg = f"wi_{n:0>32}", f"asg_{n:0>32}", f"msg_{n:0>32}"
    ref = ref or f"dispatch-log:{task_id}"
    emit_batch(root, [
        {"event_type": "work_item", "emitter": "dispatch-task", "fleet": fl,
         "source_ref": ref, "occurred_at": ts,
         "payload": {"work_item_id": wi, "title": title, "created_by": f"bot:{fl}/mgr",
                     "workstream_id": "ws-test"}},
        {"event_type": "assignment", "emitter": "dispatch-task", "fleet": fl,
         "source_ref": ref, "occurred_at": ts,
         "payload": {"assignment_id": asg, "work_item_id": wi,
                     "assignee": f"bot:{fl}/{bot}", "assigned_by": f"bot:{fl}/mgr",
                     "dispatch_msg_id": msg,
                     **({"expected_by": expected_by} if expected_by else {})}},
        {"event_type": "communication", "emitter": "dispatch-task", "fleet": fl,
         "source_ref": ref, "occurred_at": ts,
         "payload": {"msg_id": msg, "sender": f"bot:{fl}/mgr", "recipient": f"bot:{fl}/{bot}",
                     "message_class": "task_request", "command_type": "task",
                     "work_item_id": wi, "assignment_id": asg, "body": "t"}}])
    return wi, asg, msg


def _drow(ts, task_id, *, manager="mgr", bot="w1", task="do the thing\nmore",
          expected_by=1788000000, plane=("", "", "")):
    """A dispatch row in the retired ledger's shape (the readers that still
    collect legacy-shaped rows compare against it)."""
    msg, wi, asg = plane
    return {"ts": ts, "manager": manager, "bot": bot, "task_id": task_id,
            "workstream": "", "task": task, "dispatched_at": 1787900000,
            "expected_by": expected_by, "claudron_hits": 0, "supersedes": "",
            "open_at_dispatch": 0, "plane_msg_id": msg, "plane_work_item_id": wi,
            "plane_assignment_id": asg}


def _rrow(ts, task_id, status, *, bot="w1", summary="done", pr_url="",
          progress="", anomaly="", plane_msg_id=""):
    """A report row in the retired ledger's shape."""
    return {"ts": ts, "bot": bot, "task_id": task_id, "status": status,
            "summary": summary, "pr_url": pr_url, "issues": "", "skill": "",
            "progress": progress, "artifact": "", "task_anomaly": anomaly,
            "plane_msg_id": plane_msg_id}


def _write(path: Path, rows, *, extra_lines=()):
    """JSON lines to *path* — for the suites that still pin a legacy row shape."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "".join(extra_lines))


# --- what a report's notice leaves on the plane (#2842): the report, the
# receipt its manager's prompt hook records, the manager's ack, and the row its
# check-in beat records when it sends. --------------------------------------

def _report_to(root, n, at, *, to="mgr", status="completed", sender="w1"):
    """An unlinked report as the report door lands it: the `report`
    communication addressed to *to*, then its report_status marker."""
    initialize_plane(root)
    msg = f"msg_{'c' * 24}{n:0>8x}"
    ref = f"report-back:{msg}"
    emit_batch(root, [
        {"event_type": "communication", "emitter": "report-back", "fleet": F,
         "source_ref": ref, "occurred_at": at,
         "payload": {"msg_id": msg, "sender": f"bot:{F}/{sender}", "recipient": f"bot:{F}/{to}",
                     "recipient_raw": to, "message_class": "report", "body": "r"}},
        {"event_type": "system", "emitter": "report-back", "fleet": F,
         "source_ref": ref, "occurred_at": at,
         "payload": {"event": "report_status", "subject_kind": "actor",
                     "subject": f"bot:{F}/{sender}", "data": {"status": status, "msg_id": msg}}}])
    return msg


def with_messages(facts):
    """*facts* with the message of each report_status marker ahead of it, as every report door writes the two."""
    batch = []
    for fact in facts:
        if fact["payload"].get("event") == "report_status":
            sender = fact["payload"]["subject"]
            batch.append({**fact, "event_type": "communication", "payload": {
                "msg_id": fact["source_ref"].partition(":")[2], "sender": sender,
                "recipient": sender.partition("/")[0] + "/mgr", "message_class": "report", "body": "r"}})
        batch.append(fact)
    return batch


def _receipt(root, msg, dest="mgr"):
    """The `received` row the receiving bot's prompt hook records for *msg*."""
    emit_batch(root, [{"event_type": "transmission", "emitter": "dispatch-in-hook", "fleet": F,
                       "payload": {"msg_id": msg, "attempt_no": 1, "carrier": "tmux",
                                   "destination": dest, "state": "received", "received_bytes": 1,
                                   "received_sha256": "sha256:" + "0" * 64}}])


def _receipt_history(root, dest="mgr", *, msg="msg_" + "d" * 32):
    """A message *msg* to *dest* that it received, so a missing receipt means
    something. A second bot's history needs a *msg* of its own."""
    initialize_plane(root)
    emit_batch(root, [{"event_type": "communication", "emitter": "t", "fleet": F,
                       "payload": {"msg_id": msg, "sender": f"bot:{F}/w1", "recipient": f"bot:{F}/{dest}",
                                   "recipient_raw": dest, "message_class": "chat", "body": "hello"}}])
    _receipt(root, msg, dest)


def _checkin_triggered(root, at, bot="mgr"):
    """A checkin_triggered row as emit_fleet_event lands it, stamped *at* when
    the beat sent `/checkin`."""
    import hashlib
    initialize_plane(root)
    emit_batch(root, [{"event_type": "system", "emitter": "manager-checkin", "fleet": F,
                       "source_ref": "fleet-events:sha:" + hashlib.sha256(f"{at} {bot}".encode()).hexdigest(),
                       "occurred_at": at,
                       "payload": {"event": "checkin_triggered", "subject_kind": "actor",
                                   "subject": f"bot:{F}/{bot}",
                                   "data": {"source": "manager-checkin",
                                            "data": {"bot": bot, "min_gap_s": 2700}}}}])


def _reports_acked(root, through, bot="mgr"):
    """`fleet reports ack` by *bot*, through the report *through*."""
    with ro(root) as conn:
        seq = conn.execute("SELECT ingest_seq FROM communications WHERE msg_id = ?",
                           (through,)).fetchone()[0]
    emit_batch(root, [{"event_type": "system", "emitter": "brief", "fleet": F,
                       "payload": {"event": "reports_acked", "subject_kind": "actor",
                                   "subject": f"bot:{F}/{bot}",
                                   "data": {"acked_through_seq": seq,
                                            "acked_through_ts": "2026-11-22T12:05:00Z", "count": 1}}}])


def _checkin_decision(root, n, bot="mgr"):
    """The `checkin_decision` row `checkin record` lands for *bot* (the quiet
    gate's proof that the check-in a beat started finished). Returns its id."""
    ck = f"ck_{n:0>32}"
    initialize_plane(root)
    emit_batch(root, [{"event_type": "system", "emitter": "checkin-record", "fleet": F,
                       "source_ref": f"checkin:{ck}",
                       "payload": {"event": "checkin_decision", "subject_kind": "actor",
                                   "subject": f"bot:{F}/{bot}",
                                   "data": {"schema": 1, "checkin_id": ck, "action": "nothing"}}}])
    return ck


def _fleet_event(root, event, bot="w1", at=None):
    """A fleet event as emit_fleet_event lands it (`activity_stuck` is critical,
    `checkin_skipped` a notice)."""
    import hashlib
    from datetime import datetime, timezone
    at = at or datetime.now(timezone.utc).isoformat()
    emit_batch(root, [{"event_type": "system", "emitter": "t", "fleet": F,
                       "source_ref": "fleet-events:sha:" + hashlib.sha256(f"{at} {event} {bot}".encode()).hexdigest(),
                       "occurred_at": at,
                       "payload": {"event": event, "subject_kind": "actor", "subject": f"bot:{F}/{bot}",
                                   "data": {"source": "t", "data": {"bot": bot}}}}])
