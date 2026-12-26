"""`task list --as-of`: the tasks as they stood at a past moment, from made-up records."""
import json
import sqlite3

import pytest

from claudlobby.plane.db import db_file
from claudlobby.plane.migrations import migrate
from claudlobby.task_queries import InvalidTaskCursorError, PastMomentError, list_tasks, past_moment
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation and short socket root
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import _call, active  # noqa: F401 — an activated fleet with its record
from tests.test_task_state import _assignment, _event, _insert, _task

START = "2026-09-01T00:00:00+00:00"


def day(number):
    return f"2026-09-{number:02}T12:00:00+00:00"


def _starts(conn, when=START):
    """The record's first ledger row, ahead of every row the helpers write."""
    conn.execute("INSERT INTO ingest_ledger (ingest_seq, event_id, family, ingested_at) VALUES (0, 'start', 'test', ?)",
                 (when,))


def _dated(conn, table, when):
    conn.execute(f"UPDATE {table} SET occurred_at=? WHERE ingest_seq=(SELECT MAX(ingest_seq) FROM {table})", (when,))


def _opened(conn, tid, when, **fields):
    _task(conn, tid, **fields)
    _dated(conn, "work_items", when)


def _assigned(conn, aid, tid, when, **fields):
    _assignment(conn, aid, tid, **fields)
    _dated(conn, "assignments", when)


def _happened(conn, tid, aid, name, when, **fields):
    _event(conn, tid, aid, name, **fields)
    _dated(conn, "events", when)


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:", isolation_level=None)
    migrate(db)
    _starts(db)
    yield db
    db.close()


def _then(conn, when, **filters):
    page = list_tasks(conn, fleet_uid="fleet_a", as_of=past_moment(conn, when)[0], **filters)
    return {task.task_id: task for task in page.items}


def test_a_task_is_open_from_when_it_was_opened_until_it_ended(conn):
    _opened(conn, "wi_ends", day(2))
    _assigned(conn, "asg_ends", "wi_ends", day(3))
    _happened(conn, "wi_ends", "asg_ends", "completed", day(8))
    _opened(conn, "wi_later", day(9))

    assert list(_then(conn, day(5))) == ["wi_ends"]
    assert _then(conn, day(5))["wi_ends"].state == "assigned"
    assert list(_then(conn, day(8))) == []  # ended at that very moment
    assert list(_then(conn, day(10))) == ["wi_later"]
    assert _then(conn, day(10), state="completed")["wi_ends"].state == "completed"


def test_the_state_filter_reads_the_state_of_that_moment(conn):
    _opened(conn, "wi_block", day(2))
    _assigned(conn, "asg_block", "wi_block", day(2))
    _happened(conn, "wi_block", "asg_block", "blocked_waiting", day(4))
    _happened(conn, "wi_block", "asg_block", "resumed", day(7))

    assert list(_then(conn, day(5), state="blocked")) == ["wi_block"]
    assert list(_then(conn, day(8), state="blocked")) == []
    assert _then(conn, day(8))["wi_block"].state == "active"


def test_a_task_handed_on_reads_with_the_worker_of_that_moment(conn):
    _opened(conn, "wi_hand", day(2))
    _assigned(conn, "asg_first", "wi_hand", day(2))
    _happened(conn, "wi_hand", "asg_first", "reassigned", day(6))
    _assigned(conn, "asg_second", "wi_hand", day(6))
    conn.execute("UPDATE assignments SET assignee_uid='actor_next' WHERE assignment_id='asg_second'")

    before = _then(conn, day(4), bot_uid="actor_worker")["wi_hand"]
    assert before.current_assignment.assignment_id == "asg_first"
    assert [a.assignment_id for a in before.assignments] == ["asg_first"]
    assert _then(conn, day(4), bot_uid="actor_next") == {}
    assert _then(conn, day(7), bot_uid="actor_next")["wi_hand"].current_assignment.assignment_id == "asg_second"


def test_deadline_and_workstream_are_the_ones_in_force_then(conn):
    _opened(conn, "wi_moves", day(2))
    _assigned(conn, "asg_moves", "wi_moves", day(2))
    _happened(conn, "wi_moves", "asg_moves", "deadline_changed", day(6), deadline="2026-09-20T00:00:00Z")
    _insert(conn, "events", kind="system", subject_kind="fleet", subject_uid="fleet_a", event="task_moved", detail=json.dumps(
        {"task_id": "wi_moves", "from_workstream_id": "ws_goal", "to_workstream_id": "ws_other"}))
    _dated(conn, "events", day(6))

    before, after = _then(conn, day(5))["wi_moves"], _then(conn, day(7))["wi_moves"]
    assert (before.current_assignment.expected_by, before.workstream_id) == ("2026-09-02T00:00:00Z", "ws_goal")
    assert (after.current_assignment.expected_by, after.workstream_id) == ("2026-09-20T00:00:00Z", "ws_other")


def test_an_event_dated_before_its_own_task_keeps_the_task(conn):
    """Clocks differ. The event names rows that carry a later time, and the task must not drop out."""
    _opened(conn, "wi_skew", day(12))
    _assigned(conn, "asg_skew", "wi_skew", day(12))
    _happened(conn, "wi_skew", "asg_skew", "accepted", day(10))

    task = _then(conn, day(11))["wi_skew"]
    assert (task.state, task.current_assignment.assignment_id, task.issues) == ("active", "asg_skew", ())


@pytest.mark.parametrize("unreadable", ["yesterday", "2026-09-03T10:00:00"])
def test_a_time_that_cannot_be_read_counts_and_is_named(conn, unreadable):
    _opened(conn, "wi_odd", day(2))
    _assigned(conn, "asg_odd", "wi_odd", unreadable)

    page = list_tasks(conn, fleet_uid="fleet_a", as_of=past_moment(conn, day(5))[0])
    assert [a.assignment_id for a in page.items[0].assignments] == ["asg_odd"]
    assert [(issue.code, issue.task_id, issue.assignment_id, issue.blocking) for issue in page.issues] == [
        ("unreadable_time", "wi_odd", "asg_odd", False)]


def test_times_are_compared_as_moments_not_as_text(conn):
    _opened(conn, "wi_zone", "2026-09-05T13:00:00+02:00")  # 11:00 UTC

    assert list(_then(conn, "2026-09-05T11:30:00Z")) == ["wi_zone"]
    assert list(_then(conn, "2026-09-05T12:30:00+02:00")) == []


def test_a_cursor_belongs_to_its_moment(conn):
    for tid in ("wi_a", "wi_b", "wi_c"):
        _opened(conn, tid, day(2))
    moment = past_moment(conn, day(5))[0]
    first = list_tasks(conn, fleet_uid="fleet_a", limit=2, as_of=moment)
    rest = list_tasks(conn, fleet_uid="fleet_a", limit=2, as_of=moment, cursor=first.next_cursor)
    assert [t.task_id for t in (*first.items, *rest.items)] == ["wi_a", "wi_b", "wi_c"]
    now = list_tasks(conn, fleet_uid="fleet_a", limit=2)
    for other in ({"as_of": past_moment(conn, day(6))[0], "cursor": first.next_cursor},
                  {"cursor": first.next_cursor}, {"as_of": moment, "cursor": now.next_cursor}):
        with pytest.raises(InvalidTaskCursorError):
            list_tasks(conn, fleet_uid="fleet_a", limit=2, **other)


@pytest.mark.parametrize("asked, says", [
    ("2026-09-05", "needs a time with its zone"),
    ("last Tuesday", "needs a time with its zone"),
    ("2999-01-01T00:00:00Z", "a time that has passed"),
    ("2026-08-31T23:59:59Z", "record starts at 2026-09-01T00:00:00.000000Z"),
])
def test_a_moment_the_record_cannot_answer_is_refused(conn, asked, says):
    with pytest.raises(PastMomentError, match=says):
        past_moment(conn, asked)


def test_a_record_with_no_readable_start_is_refused():
    db = sqlite3.connect(":memory:", isolation_level=None)
    migrate(db)
    with pytest.raises(PastMomentError, match="does not say when it starts"):  # nothing recorded
        past_moment(db, day(5))
    db.execute("INSERT INTO ingest_ledger (event_id, family, ingested_at) VALUES ('e', 'test', 't')")
    with pytest.raises(PastMomentError, match="does not say when it starts"):  # a time that cannot be read
        past_moment(db, day(5))
    db.close()


def test_the_command_answers_for_the_moment_and_says_where_the_record_starts(active, capsys):  # noqa: F811
    root, host = active
    from claudlobby.activation_identity import read_current_identity_bindings
    fleet_uid = read_current_identity_bindings(root, "example", package=host.package)["fleet_uid"]
    with sqlite3.connect(db_file(root)) as db:
        _starts(db)
        _opened(db, "wi_ran", day(2), fleet_uid=fleet_uid)
        _assigned(db, "asg_ran", "wi_ran", day(2), fleet_uid=fleet_uid)
        _happened(db, "wi_ran", "asg_ran", "completed", day(8), fleet_uid=fleet_uid)

    data = _call(capsys, root, "task", "list", "--as-of", "2026-09-05T14:00:00+02:00")["data"]
    assert [(item["task_id"], item["state"]) for item in data["items"]] == [("wi_ran", "assigned")]
    assert (data["as_of"], data["record_starts"]) == ("2026-09-05T12:00:00.000000Z", "2026-09-01T00:00:00.000000Z")
    assert "as_of" not in _call(capsys, root, "task", "list")["data"]
    early = _call(capsys, root, "task", "list", "--as-of", "2026-08-01T00:00:00Z", expected=2)["error"]
    assert early["code"] == "invalid_argument" and "record starts at 2026-09-01" in early["message"]
    both = _call(capsys, root, "task", "list", "--state", "completed", "--since", day(1), "--as-of", day(5),
                 expected=2)["error"]
    assert both["code"] == "invalid_argument" and "--as-of and --since" in both["message"]
