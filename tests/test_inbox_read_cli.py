"""Public fleet inbox projection over selected private Plane history."""

import json
import sqlite3
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from claudlobby import brief
from claudlobby.__main__ import main
from claudlobby.activation_identity import read_current_identity_bindings
from claudlobby.paths import load_lib_module
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.report_payload import ReportPayload, encode_report_facts
from tests.package_fixtures import source_package
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private socket root
from tests.test_releases import installed  # noqa: F401 — cold fixture dependency
from tests.test_task_read_cli import active  # noqa: F401 — selected private release
from tests.test_task_read_cli import TASK_HEX, _check_page, _event_plane, _events_printed
from tests.test_task_state import _assignment, _event, _insert, _task


def test_inbox_keeps_fleet_work_and_viewer_reports_separate(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    # The sealed fixture's native package is intentionally minimal. Use the
    # real installed reader through brief's existing import seam.
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_inbox", fleet_uid=bindings["fleet_uid"])
        conn.execute("UPDATE work_items SET project_key=NULL, workstream_id=NULL "
                     "WHERE work_item_id='wi_inbox'")
        raise_id = _event(conn, "wi_inbox", None, "escalated", fleet_uid=bindings["fleet_uid"],
                          actor_uid="actor_manager", detail='{"by":"manager","question":"Which\\u001b[2J priority?"}')
        _assignment(conn, "asg_orphan", "wi_missing", fleet_uid=bindings["fleet_uid"])

    (root / "state/plane/capture.json").write_text('{"*":"full"}')
    for number in (1, 2):
        facts = encode_report_facts(
            ReportPayload("completed", summary=f"Result {number}"),
            fleet="example", sender="bot:example/worker", recipient="bot:example/manager",
            msg_id=f"msg_{number:032x}",
            event_ids=(f"ev_{number * 2:032x}", f"ev_{number * 2 + 1:032x}"),
            occurred_at=f"2026-09-28T12:0{number}:00Z")
        emit_batch(root, facts, require_commit=True)
    with sqlite3.connect(db_file(root)) as conn:
        first_seq = conn.execute("SELECT ingest_seq FROM communications WHERE msg_id=?",
                                 (f"msg_{1:032x}",)).fetchone()[0]
    emit_batch(root, [brief.ack_request("example", "worker", acked_through_seq=first_seq,
                                        acked_through_ts="2026-09-28T12:01:00Z", count=1)],
               require_commit=True)

    down = [{"event_type": "system", "emitter": "test", "fleet": "example", "source_ref": f"fleet-events:sha:{at}",
             "occurred_at": datetime.now(timezone.utc).isoformat(),
             "payload": {"event": "service_down", "subject_kind": "actor", "subject": "bot:example/manager",
                         "data": {"source": "pulse", "data": {"unit": "manager.service"}}}} for at in range(2)]
    emit_batch(root, down, require_commit=True)

    def counts():
        with sqlite3.connect(db_file(root)) as conn:
            return (conn.execute("SELECT COUNT(*) FROM identity_registry").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM ingest_ledger").fetchone()[0])

    before = counts()

    def inbox(*flags, expected=0):
        assert main(["--root", str(root), "--json", "fleet", "inbox", *flags]) == expected
        result = json.loads(capsys.readouterr().out)
        assert result["schema_version"] == 1 and result["request_id"] is None
        assert result["command"] == "fleet.inbox" and result["ok"] is (expected == 0)
        assert result["release_id"] == None
        return result

    for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_NAME": "example",
                       "BOT_ID": "manager"}.items():
        monkeypatch.setenv(key, value)
    first = inbox("--limit", "1")["data"]
    assert first["viewer"] == "bot:example/manager"
    assert first["viewer_selection"] == "generated"
    assert [item["task_id"] for item in first["work"]["items"]] == ["wi_inbox"]
    assert first["work"]["items"][0]["state"] == "queued"  # unassigned intake remains visible
    assert [item["message_id"] for item in first["reports"]["items"]] == [f"msg_{1:032x}"]
    assert "ack_cursor" not in first and first["reports"]["ack_cursor"] is None
    assert first["attention"]["recorded_escalations"] == [{
        "task_id": "wi_inbox", "assignment_id": None, "event_id": raise_id,
        "actor_uid": "actor_manager", "occurred_at": "2026-09-01T00:00:00Z",
        "by": "manager", "question": "Which\x1b[2J priority?",
        "question_id": raise_id, "asker_uid": None, "asker_alias": None, "choices": None,
        "cannot_answer": "not_proven"}]
    assert first["attention"]["escalation_observation"] == (
        "currently_open_task_escalations_including_queued_work")
    assert first["attention"]["alert_window_hours"] == brief.ALERT_WINDOW_H
    assert first["attention"]["alerts_observation"] == "recent_recorded_incomplete"
    assert first["attention"]["alert_read_position"] is None
    alerts = first["attention"]["alerts"]  # the brief's own section: one entry for each problem
    assert (alerts["events"], alerts["problems"], alerts["shown"][0]["about"], alerts["shown"][0]["count"]) == (
        2, 1, {"unit": "manager.service"}, 2)
    assert first["next_cursor"]
    second = inbox("--limit", "1", "--cursor", first["next_cursor"])["data"]
    assert second["work"]["items"] == []  # exhausted work lane cannot restart
    assert [(issue["code"], issue["task_id"], issue["assignment_id"])
            for issue in second["work"]["issues"]] == [
                ("dangling_assignment", "wi_missing", "asg_orphan")]
    assert second["attention"]["recorded_escalations"] == first["attention"]["recorded_escalations"]
    assert [item["message_id"] for item in second["reports"]["items"]] == [f"msg_{2:032x}"]
    assert second["next_cursor"] is None
    assert main(["--root", str(root), "fleet", "inbox", "--limit", "1",
                 "--cursor", first["next_cursor"]]) == 0
    plain = capsys.readouterr().out
    assert "Open work on this page: 0" in plain
    assert "critical alerts in last 24h: 1 problem in 2 events" in plain
    assert "currently open task escalations (including queued work): 1" in plain
    assert f"task escalation wi_inbox\tassignment=-\tevent={raise_id}\tquestion=Which\\u001b[2J priority?" in plain and "\x1b" not in plain
    assert "Work history caveat: 1 recorded issue(s), 1 blocking" in plain
    assert "work issue dangling_assignment\ttask=wi_missing assignment=asg_orphan" in plain

    worker = inbox("--bot", "worker")["data"]
    assert worker["viewer"] == "bot:example/worker" and worker["viewer_selection"] == "explicit"
    assert worker["attention"]["alerts"]["shown"] == []  # another bot's alert
    assert main(["--root", str(root), "fleet", "inbox", "--bot", "worker"]) == 0
    # This record is younger than the window, so "none" would say too much.
    assert "critical alerts in last 24h: none in what could be read" in capsys.readouterr().out
    assert [item["task_id"] for item in worker["work"]["items"]] == ["wi_inbox"]
    assert [item["message_id"] for item in worker["reports"]["items"]] == [f"msg_{2:032x}"]
    assert worker["reports"]["read_position"]["acked_through_seq"] == first_seq
    assert inbox("--bot", "worker", "--limit", "1", "--cursor", first["next_cursor"],
                 expected=2)["error"]["code"] == "invalid_argument"

    for key in ("BOT_ID", "FLEET_NAME", "CLAUDLOBBY_ROOT"):
        monkeypatch.delenv(key)
    operator = inbox()["data"]
    assert operator["viewer"] == "bot:example/manager"
    assert operator["viewer_selection"] == "manager_default"
    assert [item["task_id"] for item in operator["work"]["items"]] == ["wi_inbox"]
    assert counts() == before  # reads never register a human or ACK a report


def test_inbox_says_none_only_while_no_event_is_known_to_be_lost(active, monkeypatch, capsys):  # noqa: F811
    root, _host = active
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    with sqlite3.connect(db_file(root)) as conn:  # a record that is older than the window
        conn.execute("UPDATE ingest_ledger SET ingested_at='2026-01-01T00:00:00Z'")

    def said():
        assert main(["--root", str(root), "fleet", "inbox", "--bot", "worker"]) == 0
        return capsys.readouterr().out

    assert "critical alerts in last 24h: none\n" in said()
    (root / "state/plane/.emit-losses").write_text(f"{int(time.time()) - 60}\tstage_empty\t-\t.1-ev_x.batch.9.tmp\n")
    lost = said()
    assert "critical alerts in last 24h: none in what could be read\n" in lost
    assert "inbox alerts labeled: 1 emit(s) on this host were NOT recorded in the last 24 h" in lost


def test_inbox_loads_the_tasks_of_the_fleet_once(active, monkeypatch, capsys):  # noqa: F811
    """The open work, the waiting questions and the blocked workstreams come from one read of the fleet's tasks."""
    root, host = active
    fleet = read_current_identity_bindings(root, "example", package=host.package)["fleet_uid"]
    with sqlite3.connect(db_file(root)) as conn:
        for tid, wid, event in (("wi_asked", "ws_waits", "escalated"), ("wi_ended", "ws_ended", "cancelled")):
            _insert(conn, "workstreams", workstream_id=wid, title=wid, opened_by_uid="actor_manager", fleet_uid=fleet)
            _insert(conn, "events", kind="workstream", workstream_id=wid, event="blocked", fleet_uid=fleet)
            _task(conn, tid, fleet_uid=fleet)
            conn.execute("UPDATE work_items SET workstream_id=? WHERE work_item_id=?", (wid, tid))
            _event(conn, tid, None, event, fleet_uid=fleet)
    doors, loads = load_lib_module(source_package().native, "dispatch-overdue.py"), []
    open_plane = doors.open_plane

    def watched(**scope):
        session = open_plane(**scope)
        session.conn.set_trace_callback(lambda sql: loads.append(sql) if sql.startswith("SELECT * FROM work_items") else None)
        return session

    monkeypatch.setattr(doors, "open_plane", watched)
    monkeypatch.setattr(brief, "load_dispatch_doors", lambda paths: doors)
    assert main(["--root", str(root), "--json", "fleet", "inbox"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert [item["task_id"] for item in data["work"]["items"]] == ["wi_asked"]
    assert [row["task_id"] for row in data["attention"]["recorded_escalations"]] == ["wi_asked"]
    # Both workstreams were blocked; the other one ended with its only task.
    assert [row["id"] for row in data["attention"]["blocked_workstream_waits"]] == ["ws_waits"]
    assert len(loads) == 1


def test_inbox_says_which_instructions_wait_and_a_failed_lookup_costs_only_that(active, monkeypatch, capsys):  # noqa: F811
    from claudlobby import task_queries
    root, host = active
    fleet = read_current_identity_bindings(root, "example", package=host.package)["fleet_uid"]
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_one", fleet_uid=fleet)
        _assignment(conn, "asg_one", "wi_one", fleet_uid=fleet)
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    copy = root / "state/waiting-messages/example/worker" / f"0-msg_{'a' * 32}.json"
    copy.parent.mkdir(parents=True)
    copy.write_text("{}")

    def inbox():
        assert main(["--root", str(root), "--json", "fleet", "inbox"]) == 0
        data = json.loads(capsys.readouterr().out)["data"]
        assert main(["--root", str(root), "fleet", "inbox"]) == 0
        lines = capsys.readouterr().out.splitlines()
        assert [item["task_id"] for item in data["work"]["items"]] == ["wi_one"]
        (row,) = (line for line in lines if line.startswith("task wi_one\tassigned\t"))
        lost = [one for one in data["attention"]["degraded"] if one["field"].startswith("work.")]
        return data["work"]["instructions_states"], row.rpartition("\t")[2], lost, lines

    monkeypatch.setattr(task_queries, "read_instructions", lambda conn, assignments, waiting: {
        one.assignment_id: task_queries.Instructions("waits", None, None) for one in assignments if waiting == {copy.stem[2:]}})
    assert inbox()[:3] == ({"asg_one": "waits"}, "instructions waits", [])

    def broken(conn, assignments, waiting):
        raise sqlite3.OperationalError("no such column")

    monkeypatch.setattr(task_queries, "read_instructions", broken)
    states, last, (lost,), lines = inbox()
    assert states == {} and "instructions" not in last
    assert (lost["field"], lost["mode"]) == ("work.instructions_states", "labeled") and "no such column" in lost["reason"]
    assert f"inbox work.instructions_states labeled: {lost['reason']}" in lines



def test_git_inbox_cursor_binds_committed_config_not_null_release(active, monkeypatch, capsys):
    from tests.test_task_read_cli import _use_git_current
    from claudlobby import active_config
    root, host = active
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    with sqlite3.connect(db_file(root)) as conn:
        _task(conn, "wi_git_inbox_one", fleet_uid=bindings["fleet_uid"])
        _task(conn, "wi_git_inbox_two", fleet_uid=bindings["fleet_uid"])
    root, package, snapshot = _use_git_current(active, monkeypatch)
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    def read(*args, expected=0):
        assert main(["--root", str(root), "--json", "fleet", "inbox", "--limit", "1", *args]) == expected
        return json.loads(capsys.readouterr().out)
    first = read()
    assert first["release_id"] is None
    assert first["data"]["source_revision"] == package.source_revision
    assert first["data"]["config_fingerprint"] == snapshot["fingerprint"]
    cursor = first["data"]["next_cursor"]
    assert cursor
    changed = json.loads(json.dumps(snapshot))
    changed["fleets"]["example"]["fleet"] += "\n# next config epoch\n"
    changed["fingerprint"] = active_config._fingerprint(changed)
    active_config.publish_current_config(changed, installation=package.installation,
                                         expected_previous=snapshot["fingerprint"])
    assert read("--cursor", cursor, expected=2)["error"]["code"] == "invalid_argument"


def test_inbox_work_prints_each_event_once_and_keeps_every_fact(active, monkeypatch, capsys):  # noqa: F811
    from claudlobby.task_queries import list_tasks
    root, host = active
    fleet = _event_plane(root, host)
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    assert main(["--root", str(root), "--json", "fleet", "inbox"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    with sqlite3.connect(db_file(root)) as conn:
        page = list_tasks(conn, fleet_uid=fleet, state="open")
    old = _check_page(data, data["work"], page.items)  # the whole inbox is walked for copies
    work = data["work"]
    assert [item["task_id"] for item in work["items"]] == ["wi_other", "wi_one", TASK_HEX]
    # Main printed TASK_HEX's one event three times: in the task's history, in its
    # assignment's and under its current assignment.
    (hexed,) = [e["event_id"] for e in work["events"] if e["task_id"] == TASK_HEX]
    assert _events_printed(old).count(hexed) == 3
    # Beside the items, by the ID of each current assignment: how far its instructions got.
    current = [item["current_assignment_id"] for item in work["items"] if item["current_assignment_id"]]
    assert current and work.pop("instructions_states") == dict.fromkeys(current, "none")
    # The open work is the page task list prints, in the same shape.
    assert main(["--root", str(root), "--json", "task", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)["data"]
    assert work == {key: listed[key] for key in ("items", "events", "issues")}
    # The text names it while the assignment is not accepted, and leaves every other row as it was.
    assert main(["--root", str(root), "fleet", "inbox"]) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if line.startswith("task wi_")]
    states = {item["task_id"]: item["state"] for item in work["items"]}
    assert "assigned" in states.values()
    for row in rows:
        assert row.endswith("\tinstructions none") is (
            states[row.split("\t")[0].removeprefix("task ")] == "assigned")


def _plain_in_new_york(root, monkeypatch, capsys):
    """The plain lines of a read, with New York as this computer's zone."""
    monkeypatch.setattr("claudlobby.plain_words.local_zone", lambda: ZoneInfo("America/New_York"))
    monkeypatch.setattr(brief, "load_dispatch_doors",
                        lambda paths: load_lib_module(source_package().native, "dispatch-overdue.py"))
    (root / "state/plane/capture.json").write_text('{"*":"full"}')

    def shown(*door):
        assert main(["--root", str(root), *door]) == 0
        return capsys.readouterr().out.splitlines()

    return shown


def test_inbox_says_who_has_each_task_until_when_and_since_when_a_wait_stands(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    worker, fleet = bindings["bots"]["worker"], bindings["fleet_uid"]
    shown = _plain_in_new_york(root, monkeypatch, capsys)
    held = {"held": "2099-01-02T15:00:00Z", "late": "2026-09-02T00:00:00Z", "nobody": None}
    with sqlite3.connect(db_file(root)) as conn:
        for name, deadline in held.items():
            _task(conn, f"wi_{name}", fleet_uid=fleet)
            if deadline:
                _assignment(conn, f"asg_{name}", f"wi_{name}", fleet_uid=fleet)
                conn.execute("UPDATE assignments SET assignee_uid=?, expected_by=? WHERE work_item_id=?",
                             (worker, deadline, f"wi_{name}"))
        conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:01Z'")
    emit_batch(root, [{"event_type": "workstream", "emitter": "workstream-operation", "fleet": "example",
                       "payload": {"workstream_id": "ws_wait", "title": "Colours",
                                   "opened_by": "bot:example/manager"}}], require_commit=True)
    emit_batch(root, [{"event_type": "workstream_event", "emitter": "workstream-operation", "fleet": "example",
                       "occurred_at": "2026-09-01T12:00:00Z",
                       "payload": {"workstream_id": "ws_wait", "event": "blocked",
                                   "waiting_on": "human:painter", "note": "Which\ncolour?"}}], require_commit=True)

    lines = shown("fleet", "inbox")
    rows = {line.split("\t")[0]: line for line in lines if line.startswith("task wi_")}
    since = "since 2026-08-31 20:00 EDT"
    assert rows == {
        "task wi_held": f"task wi_held\tassigned\tworker\t{since}\tdue 2099-01-02 10:00 EST\tKeep my title"
                        "\tinstructions none",
        "task wi_late": f"task wi_late\tassigned\tworker\t{since}\tdue 2026-09-01 20:00 EDT late\tKeep my title"
                        "\tinstructions none",
        "task wi_nobody": "task wi_nobody\tqueued\tnobody\tsince —\tdue —\tKeep my title"}
    # The rows are those of `task list`, so the two can't say different things about a task.
    listed = {f"task {line.split(chr(9))[0]}": f"task {line}" for line in shown("task", "list")}
    assert {key: row.removesuffix("\tinstructions none") for key, row in rows.items()} == listed
    assert ("workstream wait ws_wait\ton=human:painter\tsince 2026-09-01 08:00 EDT\tnote=Which\\ncolour?"
            in lines)


def test_inbox_report_lines_say_when_and_what_and_cut_a_long_summary(active, monkeypatch, capsys):  # noqa: F811
    root, host = active
    shown = _plain_in_new_york(root, monkeypatch, capsys)
    long = "Checked the links.\n" + "x" * 400
    for number, summary in enumerate(("The guide is written;\n two links are still to check.", long), start=1):
        emit_batch(root, encode_report_facts(
            ReportPayload("completed", summary=summary), fleet="example", sender="bot:example/worker",
            recipient="bot:example/manager", msg_id=f"msg_{number:032x}",
            event_ids=(f"ev_{number * 2:032x}", f"ev_{number * 2 + 1:032x}"),
            occurred_at=f"2026-09-28T12:0{number}:00Z"), require_commit=True)

    assert [line for line in shown("fleet", "inbox") if line.startswith("report ")] == [
        f"report msg_{1:032x}\tworker\tcompleted\t2026-09-28 08:01 EDT\t"
        "The guide is written; two links are still to check.",
        f"report msg_{2:032x}\tworker\tcompleted\t2026-09-28 08:02 EDT\t" + " ".join((long[:279] + "…").split())]
