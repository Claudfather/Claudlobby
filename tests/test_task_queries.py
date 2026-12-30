"""Scoped reads against actual SQL and the shared reducer's storage fixtures."""

import base64
import json
import re
import sqlite3

import pytest

from claudlobby.plane.migrations import migrate
from claudlobby.plane.queries import (
    _DELIVERY_MSG,
    ATTENTION_ARMS_SQL,
    TASK_STATUS_SQL,
    attention_arms_params,
)
from claudlobby import task_queries
from claudlobby.task_queries import (
    AmbiguousTaskReferenceError,
    AssignmentView,
    InvalidTaskCursorError,
    TaskNotFoundError,
    TaskQueryError,
    WrongTaskReferenceError,
    list_tasks,
    list_task_escalations,
    show_assignment,
    show_task,
)
from claudlobby.task_state import read_tasks
from tests.plane_fixtures import plan_steps
from tests.test_task_state import _assignment, _event, _insert, _task


@pytest.fixture
def conn():
    db = sqlite3.connect(":memory:", isolation_level=None)
    migrate(db)
    yield db
    db.close()


def _ids(page):
    return [task.task_id for task in page.items]


def test_intake_preserves_unassigned_work_and_legacy_terminal_history(conn):
    _task(conn, "wi_z_first")
    _task(conn, "wi_returned")
    _assignment(conn, "asg_returned", "wi_returned")
    _event(conn, "wi_returned", "asg_returned", "returned_blocked")
    _task(conn, "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-17")
    _assignment(conn, "asg_old", "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-17")
    _event(conn, "wi_old", "asg_old", "expired", emitter="report-back")
    _task(conn, "wi_a_last")
    _assignment(conn, "asg_current", "wi_a_last")
    _event(conn, "wi_a_last", "asg_current", "accepted")

    page = list_tasks(conn, fleet_uid="fleet_a")
    assert _ids(page) == ["wi_z_first", "wi_returned", "wi_a_last"]
    assert [task.state for task in page.items] == ["queued", "queued", "active"]
    assert page.next_cursor is None and page.issues == ()
    assert page.items[0].current_assignment is None
    assert page.items[0].created_by_uid == "actor_filer_not_owner"
    assert _ids(list_tasks(conn, fleet_uid="fleet_a", bot_uid="actor_worker")) == ["wi_a_last"]
    assert _ids(list_tasks(conn, fleet_uid="fleet_a", state="all", bot_uid="actor_worker")) == ["wi_old", "wi_a_last"]
    old = show_task(conn, "wi_old", fleet_uid="fleet_a")
    assert old.state == "cancelled" and old.display_ids == ("old-17",)
    assert old.current_assignment is None and old.history[0].event == "expired"
    view = show_assignment(conn, "asg_old", fleet_uid="fleet_a")
    assert view.task == old and view.assignment == old.assignments[0]
    assert view.assignment.state == "closed"


def test_cursor_continues_admission_order_without_duplicates_or_scope_drift(conn):
    for tid in ("wi_z", "wi_y", "wi_x", "wi_w"):
        _task(conn, tid)
    first = list_tasks(conn, fleet_uid="fleet_a", limit=2)
    assert _ids(first) == ["wi_z", "wi_y"] and first.next_cursor
    _assignment(conn, "asg_changed", "wi_z")
    _event(conn, "wi_z", "asg_changed", "accepted")
    _task(conn, "wi_new")
    second = list_tasks(conn, fleet_uid="fleet_a", limit=2, cursor=first.next_cursor)
    third = list_tasks(conn, fleet_uid="fleet_a", limit=2, cursor=second.next_cursor)
    assert _ids(first) + _ids(second) + _ids(third) == ["wi_z", "wi_y", "wi_x", "wi_w", "wi_new"]
    assert third.next_cursor is None
    for changed in ({"fleet_uid": "fleet_b"}, {"state": "all"},
                    {"bot_uid": "actor_worker"}, {"limit": 3}):
        kwargs = {"fleet_uid": "fleet_a", "limit": 2, "cursor": first.next_cursor, **changed}
        with pytest.raises(InvalidTaskCursorError):
            list_tasks(conn, **kwargs)
    with pytest.raises(InvalidTaskCursorError):
        list_tasks(conn, fleet_uid="fleet_a", cursor="not a cursor")
    payload = json.loads(base64.urlsafe_b64decode(first.next_cursor + "=" * (-len(first.next_cursor) % 4)))
    for oversized in (2 ** 63, 10 ** 100):
        payload["after"][0] = oversized
        forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        with pytest.raises(InvalidTaskCursorError):
            list_tasks(conn, fleet_uid="fleet_a", limit=2, cursor=forged)


def test_canonical_reads_refuse_wrong_kind_and_display_alias_with_scoped_recovery(conn):
    _task(conn, "wi_local", emitter="dispatch-task", source_ref="dispatch-log:display-7")
    _assignment(conn, "asg_local", "wi_local", source_ref="dispatch-log:display-7")
    _task(conn, "wi_private", fleet_uid="fleet_b", source_ref="dispatch-log:private-display")
    _assignment(conn, "asg_private", "wi_private", fleet_uid="fleet_b")
    for reference in ("asg_local", "display-7"):
        with pytest.raises(WrongTaskReferenceError) as raised:
            show_task(conn, reference, fleet_uid="fleet_a")
        hint = raised.value.hint
        assert hint.next_command == ("task", "show", "wi_local")
        assert (hint.candidates[0].task_id, hint.candidates[0].assignment_id) == ("wi_local", "asg_local")
        assert hint.total_matches == 1
    with pytest.raises(WrongTaskReferenceError) as raised:
        show_assignment(conn, "wi_local", fleet_uid="fleet_a")
    assert raised.value.hint.next_command == ("assignment", "show", "asg_local")
    for reference in ("wi_private", "asg_private", "private-display", "does-not-exist"):
        for query in (show_task, show_assignment):
            with pytest.raises(TaskNotFoundError) as raised:
                query(conn, reference, fleet_uid="fleet_a")
            assert raised.value.hint.candidates == () and raised.value.hint.total_matches == 0
            assert raised.value.hint.next_command == ("task", "list", "--state", "all")


def test_ambiguous_reference_keeps_closed_candidates_and_bounds_hints(conn):
    for n in range(21):
        tid, aid = f"wi_{n:02}", f"asg_{n:02}"
        _task(conn, tid, source_ref="dispatch-log:repeat")
        _assignment(conn, aid, tid, source_ref="dispatch-log:repeat")
        _event(conn, tid, aid, "completed")
    with pytest.raises(AmbiguousTaskReferenceError) as raised:
        show_task(conn, "repeat", fleet_uid="fleet_a")
    hint = raised.value.hint
    assert hint.total_matches == 21 and len(hint.candidates) == 20 and hint.next_command is None
    assert [candidate.task_id for candidate in hint.candidates] == [f"wi_{n:02}" for n in range(20)]
    assert show_task(conn, "wi_20", fleet_uid="fleet_a").state == "completed"
    # Return-to-queue keeps both the canonical intake and closed assignment
    # mapping. A wrong-kind task ID must not choose its old worker assignment.
    _task(conn, "wi_retry", source_ref="dispatch-log:retry")
    _assignment(conn, "asg_retry", "wi_retry", source_ref="dispatch-log:retry")
    _event(conn, "wi_retry", "asg_retry", "returned_blocked")
    with pytest.raises(AmbiguousTaskReferenceError) as raised:
        show_assignment(conn, "wi_retry", fleet_uid="fleet_a")
    assert {(r.task_id, r.assignment_id) for r in raised.value.hint.candidates} == {
        ("wi_retry", None), ("wi_retry", "asg_retry")}


def test_one_task_reads_alone_as_it_does_with_its_fleet(conn):
    """Every way a task's state can hang on other rows, among them other tasks' rows."""
    for tid in ("wi_plain", "wi_double", "wi_ended", "wi_cross", "wi_unscoped", "wi_events", "wi_expired",
                "wi_closed", "wi_names_expired", "wi_names_closed", "wi_closes", "wi_gone", "wi_closes_gone"):
        _task(conn, tid)
    for aid, tid in (("asg_plain", "wi_plain"), ("asg_double_1", "wi_double"), ("asg_double_2", "wi_double"),
                     ("asg_ended", "wi_ended"), ("asg_expired", "wi_expired"), ("asg_closed", "wi_closed")):
        _assignment(conn, aid, tid)
    _task(conn, "wi_future", emitter="claudlobby.tasks.v2")
    _assignment(conn, "asg_cross", "wi_cross", fleet_uid="fleet_b")
    _assignment(conn, "asg_unscoped", "wi_unscoped", fleet_uid=None)
    _event(conn, "wi_plain", "asg_plain", "accepted")
    _event(conn, "wi_ended", None, "completed")
    _event(conn, "wi_events", None, "accepted")
    _event(conn, "wi_events", None, "nudged", fleet_uid="fleet_b")
    _event(conn, "wi_events", None, "nudged", fleet_uid=None)
    # One old display ID on three tasks, one of them closed.
    for name in ("live", "peer", "over"):
        _task(conn, f"wi_{name}", emitter="dispatch-task", source_ref="dispatch-log:shared")
        _assignment(conn, f"asg_{name}", f"wi_{name}", emitter="dispatch-task", source_ref="dispatch-log:shared")
    _event(conn, "wi_over", "asg_over", "returned_blocked", emitter="report-back")
    # The sweep's expiry leaves its task open, so the event that names this assignment still blocks.
    _event(conn, "wi_expired", "asg_expired", "expired", emitter="report-back")
    _event(conn, "wi_names_expired", "asg_expired", "progress")
    # A third task's event closed the assignment that the second one names.
    _event(conn, "wi_closed", None, "completed")
    _event(conn, "wi_names_closed", "asg_closed", "progress")
    _event(conn, "wi_closes", "asg_closed", "failed", emitter="report-back")
    # The same for an assignment that is not on record at all.
    _event(conn, "wi_gone", "asg_gone", "progress")
    _event(conn, "wi_closes_gone", "asg_gone", "failed", emitter="report-back")

    fleet = read_tasks(conn, fleet_uid="fleet_a")
    assert {issue.code for task in fleet.tasks for issue in task.issues} == {
        "unknown_task_producer", "cross_fleet_assignment", "unscoped_assignment", "cross_fleet_task_event",
        "unscoped_task_event", "unlinked_assignment_event", "multiple_current_assignments",
        "current_assignment_on_terminal_task", "legacy_display_closure_disagreement",
        "ambiguous_active_display_id", "mismatched_task_event", "dangling_task_event"}
    for task in fleet.tasks:
        assert show_task(conn, task.task_id, fleet_uid="fleet_a") == task
        for assignment in task.assignments:
            if assignment.fleet_uid == "fleet_a":
                view = show_assignment(conn, assignment.assignment_id, fleet_uid="fleet_a")
                assert view == AssignmentView(assignment, task)


def test_a_full_id_costs_less_than_a_step_for_each_task_more_in_the_fleet(conn):
    """A command that changes a task shows it more than once, and each time read every task of the fleet."""
    def costs():
        for query, reference in ((show_task, "wi_0"), (show_assignment, "asg_0")):
            steps: list[None] = []
            conn.set_progress_handler(lambda: steps.append(None), 1)
            query(conn, reference, fleet_uid="fleet_a")
            conn.set_progress_handler(None, 0)
            yield len(steps)

    taken = []
    for more in (range(2), range(2, 60)):
        for n in more:
            _task(conn, f"wi_{n}")
            _assignment(conn, f"asg_{n}", f"wi_{n}")
            _event(conn, f"wi_{n}", f"asg_{n}", "accepted")
        taken.append(tuple(costs()))
    for small, large in zip(*taken):
        assert small and large - small < 58, "less than one step for each task that the larger fleet holds more"


def test_escalations_follow_current_work_and_expose_broken_history(conn):
    _task(conn, "wi_future", emitter="claudlobby.tasks.v2")
    _task(conn, "wi_double")
    _assignment(conn, "asg_one", "wi_double")
    _assignment(conn, "asg_two", "wi_double")
    _event(conn, "wi_double", None, "escalated", detail='{"question":"unresolved"}')
    _assignment(conn, "asg_orphan", "wi_missing")
    _task(conn, "wi_cross")
    _assignment(conn, "asg_cross", "wi_cross", fleet_uid="fleet_b")
    _task(conn, "wi_queued")
    queued_raise = _event(conn, "wi_queued", None, "escalated", actor_uid="actor_manager",
                          detail='{"by":"manager","question":"Which priority?"}')
    _event(conn, "wi_queued", None, "nudged")

    escalations = list_task_escalations(conn, fleet_uid="fleet_a")
    assert [(row.task_id, row.assignment_id) for row in escalations.items] == [("wi_queued", None)]
    queued = escalations.items[0]
    assert (queued.event_id, queued.actor_uid, queued.by, queued.question) == (
        queued_raise, "actor_manager", "manager", "Which priority?")
    assert queued.occurred_at == "2026-09-01T00:00:00Z"

    _task(conn, "wi_linked")
    _assignment(conn, "asg_old", "wi_linked")
    linked_raise = _event(conn, "wi_linked", "asg_old", "escalated",
                          detail='{"question":"Need review"}')
    assert [(row.task_id, row.event_id) for row in list_task_escalations(
        conn, fleet_uid="fleet_a").items] == [("wi_queued", queued_raise), ("wi_linked", linked_raise)]
    _assignment(conn, "asg_queued", "wi_queued")
    assert [row.task_id for row in list_task_escalations(conn, fleet_uid="fleet_a").items] == [
        "wi_queued", "wi_linked"]
    _event(conn, "wi_queued", "asg_queued", "progress")
    assert [row.task_id for row in list_task_escalations(conn, fleet_uid="fleet_a").items] == ["wi_linked"]
    _event(conn, "wi_queued", "asg_queued", "returned_blocked")
    assert [row.task_id for row in list_task_escalations(conn, fleet_uid="fleet_a").items] == ["wi_linked"]
    _event(conn, "wi_linked", "asg_old", "superseded")
    _assignment(conn, "asg_new", "wi_linked")
    _event(conn, "wi_linked", "asg_old", "escalated", detail='{"question":"stale"}')
    assert list_task_escalations(conn, fleet_uid="fleet_a").items == ()
    replacement_raise = _event(conn, "wi_linked", "asg_new", "escalated")
    replacement = list_task_escalations(conn, fleet_uid="fleet_a").items[0]
    assert (replacement.task_id, replacement.assignment_id, replacement.event_id,
            replacement.by, replacement.question) == ("wi_linked", "asg_new", replacement_raise, None, None)
    _event(conn, "wi_linked", "asg_old", "progress")  # late stale history cannot answer the current raise
    assert list_task_escalations(conn, fleet_uid="fleet_a").items == (replacement,)

    page = list_tasks(conn, fleet_uid="fleet_a")
    assert _ids(page) == ["wi_queued", "wi_linked"]
    assert {issue.code for issue in page.issues} == {
        "unknown_task_producer", "multiple_current_assignments", "dangling_assignment", "cross_fleet_assignment"}
    assert {issue.code for issue in list_task_escalations(conn, fleet_uid="fleet_a").issues} == {
        "unknown_task_producer", "multiple_current_assignments", "dangling_assignment", "cross_fleet_assignment"}
    assert _ids(list_tasks(conn, fleet_uid="fleet_a", state="all")) == [
        "wi_future", "wi_double", "wi_cross", "wi_queued", "wi_linked"]
    future = show_task(conn, "wi_future", fleet_uid="fleet_a")
    assert future.state is None and future.blockers[0].code == "unknown_task_producer"
    view = show_assignment(conn, "asg_one", fleet_uid="fleet_a")
    assert view.task.current_assignment is None and view.task.blockers[0].code == "multiple_current_assignments"
    with pytest.raises(TaskNotFoundError):
        show_assignment(conn, "asg_cross", fleet_uid="fleet_a")
    with pytest.raises(WrongTaskReferenceError) as raised:
        show_assignment(conn, "wi_cross", fleet_uid="fleet_a")
    assert raised.value.hint.next_command == ("task", "show", "wi_cross")
    assert raised.value.hint.candidates[0].assignment_id is None


def test_queries_preserve_read_only_connection_and_validate_bounds(conn):
    _task(conn, "wi_read")
    _assignment(conn, "asg_read", "wi_read")
    before = conn.total_changes
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    list_tasks(conn, fleet_uid="fleet_a", limit=1000)
    list_task_escalations(conn, fleet_uid="fleet_a")
    show_task(conn, "wi_read", fleet_uid="fleet_a")
    show_assignment(conn, "asg_read", fleet_uid="fleet_a")
    assert conn.in_transaction and conn.total_changes == before
    conn.rollback()
    assert list_tasks(conn, fleet_uid="fleet_b").items == ()
    assert not conn.in_transaction
    for invalid in ({"limit": 0}, {"limit": 1001}, {"limit": True}, {"limit": "2"},
                    {"state": "unknown"}, {"fleet_uid": ""}, {"bot_uid": ""}):
        with pytest.raises(TaskQueryError):
            list_tasks(conn, **{"fleet_uid": "fleet_a", **invalid})
    with pytest.raises(TaskQueryError):
        list_task_escalations(conn, fleet_uid="")


_REQUEST = "11111111-1111-4111-8111-111111111111"


def _delivery_message(conn, msg_id, tid, aid, **fields):
    row = dict(msg_id=msg_id, sender_uid="actor_manager", sender_alias="bot:a/manager",
               recipient_uid="actor_worker", recipient_alias="bot:a/worker", recipient_raw="worker",
               message_class="task_request", command_type="task", work_item_id=tid,
               assignment_id=aid, body_bytes=0, privacy="metadata")
    row.update(fields)
    _insert(conn, "communications", **row)


def _transmission(conn, msg_id, event, attempt_no, *, occurred_at=None, host_uid=None):
    event_id = _insert(conn, "events", kind="transmission", event=event, msg_id=msg_id,
                       carrier="tmux", attempt_no=attempt_no)
    # _insert fixes the instant and the host itself, so set them afterwards.
    if occurred_at is not None:
        conn.execute("UPDATE events SET occurred_at = ? WHERE event_id = ?", (occurred_at, event_id))
    if host_uid is not None:
        conn.execute("UPDATE events SET host_uid = ? WHERE event_id = ?", (host_uid, event_id))


def _board_message(conn, assignment_id):
    """The delivery message the plane's board names for the same assignment."""
    assignment = show_assignment(conn, assignment_id, fleet_uid="fleet_a").assignment
    shown = task_queries.read_instructions(conn, [assignment])[assignment_id].message_id
    # What its attention and its task states look at is the same message.
    assert shown == conn.execute(f"SELECT {_DELIVERY_MSG} FROM assignments a WHERE a.assignment_id = ?",
                                 (assignment_id,)).fetchone()[0]
    return shown


def test_assignment_delivery_reads_each_delivery_message_and_its_attempts(conn):
    """#2379: the delivery is read from the communication `assignment deliver`
    commits and the sender's transmissions of it; nothing else counts."""
    delivery = task_queries.assignment_delivery
    first, second = "msg_" + "1" * 32, "msg_" + "2" * 32
    _task(conn, "wi_sent")
    _assignment(conn, "asg_sent", "wi_sent")
    assignment = show_assignment(conn, "asg_sent", fleet_uid="fleet_a").assignment
    assert delivery(conn, assignment) is None  # assigned, never sent
    _delivery_message(conn, first, "wi_sent", "asg_sent", source_ref="request:" + _REQUEST)
    _transmission(conn, first, "unknown", 2)
    _transmission(conn, first, "pane_submitted", 3, occurred_at="2026-09-01T00:00:05Z")
    _transmission(conn, first, "pane_submitted", 4, host_uid="host_other")  # another host's row
    # Not this assignment's delivery: the worker's report, another assignment's delivery.
    _delivery_message(conn, "msg_" + "3" * 32, "wi_sent", "asg_sent", sender_uid="actor_worker",
                      recipient_uid="actor_manager", message_class="report", command_type=None)
    _delivery_message(conn, "msg_" + "4" * 32, "wi_sent", "asg_other")
    got = delivery(conn, assignment)
    assert (got.message_id, got.message_ids) == (first, (first,))
    assert got.message_id == _board_message(conn, "asg_sent")
    assert (got.request_id, got.recorded_at) == (_REQUEST, "2026-09-01T00:00:00Z")
    assert got.attempts == 2
    assert got.last_attempt == task_queries.DeliveryAttempt(3, "pane_submitted", "2026-09-01T00:00:05Z")
    assert (got.receipt_observation, got.integrity_verdict, got.received_at) == (
        "not_recorded", "unconfirmed", None)
    _delivery_message(conn, second, "wi_sent", "asg_sent", source_ref="dispatch-log:not-a-request")
    got = delivery(conn, assignment)
    assert (got.message_id, got.message_ids) == (second, (first, second))
    assert got.message_id == _board_message(conn, "asg_sent")
    assert (got.request_id, got.attempts, got.last_attempt) == (None, 0, None)
    assert (got.receipt_observation, got.integrity_verdict) == ("not_recorded", "unknown")


def test_assignment_delivery_names_a_legacy_dispatch_message(conn):
    legacy = "msg_" + "5" * 32
    _task(conn, "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-1")
    _assignment(conn, "asg_old", "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-1",
                dispatch_msg_id=legacy)
    assignment = show_assignment(conn, "asg_old", fleet_uid="fleet_a").assignment
    got = task_queries.assignment_delivery(conn, assignment)
    assert (got.message_id, got.message_ids, got.recorded_at) == (legacy, (legacy,), None)
    _delivery_message(conn, legacy, "wi_old", "asg_old", source_ref="dispatch-log:old-1")
    _delivery_message(conn, "msg_" + "6" * 32, "wi_old", "asg_old")  # a later delivery
    got = task_queries.assignment_delivery(conn, assignment)
    assert (got.message_id, got.recorded_at) == (legacy, "2026-09-01T00:00:00Z")
    assert got.message_ids == (legacy, "msg_" + "6" * 32)
    assert got.message_id == _board_message(conn, "asg_old")


def test_instructions_say_how_far_they_got_for_each_assignment(conn):
    """#3578: one answer for every read of open work, by assignment ID."""
    conn.execute("INSERT INTO identity_registry VALUES ('fleet_a', 'fleet', 'a', NULL, 0, 't', 't')")
    for uid, alias in (("actor_worker", "bot:a/worker"), ("actor_person", "human:pat")):
        conn.execute("INSERT INTO identity_registry VALUES (?, 'actor', ?, NULL, 0, 't', 't')", (uid, alias))
    wire = {"wire_sha256": "a" * 64, "wire_bytes": 40}
    whole, cut = ({"received_sha256": digest * 64, "received_bytes": size, "destination": "worker"}
                  for digest, size in (("a", 40), ("b", 12)))
    # What is on record of each assignment's deliveries, message by message, and the answer.
    cases = {
        "nothing": ([], "none"),
        "recorded": ([[]], None),  # a delivery without an attempt on record: it may have been typed
        "typed": ([[("pane_submitted", wire)]], "typed"),
        "perhaps": ([[("unknown", None)]], "typed"),
        "failed": ([[("failed", None)]], "not_in"),
        "again": ([[("failed", None), ("pane_submitted", wire)]], "typed"),
        "refused": ([[("unknown", None), ("failed", None)]], "typed"),  # the first try may still have typed them
        "arrived": ([[("pane_submitted", wire), ("received", whole)]], "received"),
        "late": ([[("failed", None), ("received", whole)]], "received"),
        "cut": ([[("pane_submitted", wire), ("received", cut)]], "not_in"),
        "newest": ([[("pane_submitted", wire), ("received", whole)], [("failed", None)]], "not_in"),
    }
    number = 0
    for name, (messages, _state) in cases.items():
        _task(conn, f"wi_{name}")
        _assignment(conn, f"asg_{name}", f"wi_{name}")
        for rows in messages:
            number += 1
            message = f"msg_{number:032x}"
            _delivery_message(conn, message, f"wi_{name}", f"asg_{name}")
            for attempt, (event, detail) in enumerate(rows, 1):
                _insert(conn, "events", kind="transmission", event=event, msg_id=message, carrier="tmux",
                        attempt_no=attempt, detail=None if detail is None else json.dumps(detail))
    _task(conn, "wi_person")
    _assignment(conn, "asg_person", "wi_person")
    conn.execute("UPDATE assignments SET assignee_uid='actor_person' WHERE assignment_id='asg_person'")
    # An assignment of an older producer that names no message: its instructions may have gone out unlinked.
    _task(conn, "wi_older", emitter="dispatch-task")
    _assignment(conn, "asg_older", "wi_older", emitter="dispatch-task")
    assignments = [show_assignment(conn, f"asg_{name}", fleet_uid="fleet_a").assignment
                   for name in (*cases, "person", "older")]
    found = task_queries.read_instructions(conn, assignments)
    assert {assignment_id: one.state for assignment_id, one in found.items()} == {
        **{f"asg_{name}": state for name, (_messages, state) in cases.items()},
        "asg_person": None, "asg_older": None}
    for one in assignments:  # the message is the one `assignment show` names
        delivery = task_queries.assignment_delivery(conn, one)
        assert found[one.assignment_id].message_id == (delivery.message_id if delivery else None)
    assert task_queries.read_instructions(conn, []) == {}


def test_instructions_take_four_statements_at_most_however_many_assignments(conn):
    """#3578: `brief`, the inbox, the status and the board pay this on every call. A scan, or a seek on a fleet or
    an event kind alone, walks the fleet's history."""
    for n in range(30):
        _task(conn, f"wi_{n}")
        _assignment(conn, f"asg_{n}", f"wi_{n}")
        if n % 2:
            _delivery_message(conn, f"msg_{n:032x}", f"wi_{n}", f"asg_{n}")
            _insert(conn, "events", kind="transmission", event="pane_submitted", msg_id=f"msg_{n:032x}",
                    carrier="tmux", attempt_no=1)
    assignments = [show_assignment(conn, f"asg_{n}", fleet_uid="fleet_a").assignment for n in range(30)]
    for some in (assignments[:2], assignments):
        ran = []
        conn.set_trace_callback(ran.append)
        found = task_queries.read_instructions(conn, some)
        conn.set_trace_callback(None)
        assert [one.state for one in found.values()] == ["none", "typed"] * (len(some) // 2)
        assert len(ran) == 4
        for sql in ran:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
            walks = [step for step in plan
                     if step.startswith("SCAN") or re.search(r"\((fleet_uid|kind)=\?\)", step)]
            assert plan and not walks, (sql, plan)


def test_assignment_delivery_reads_by_index_never_a_scan(conn):
    """The read a manager pays on every `assignment show` (the #2378 lesson):
    each statement seeks one assignment's, message's or event's rows. A scan,
    or a seek on a fleet or an event kind alone, walks the fleet's history."""
    statements = task_queries.ASSIGNMENT_DELIVERY_STATEMENTS
    assert set(statements) == {"deliveries", "message", "attempts", "receipt", "received_at"}
    for name, sql in statements.items():
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, ("x",) * sql.count("?"))]
        walks = [step for step in plan
                 if step.startswith("SCAN") or re.search(r"\((fleet_uid|kind)=\?\)", step)]
        assert plan and not walks, (name, plan)


_BY_TASK = " INDEXED BY idx_intents_work_item"


def _board_reads():
    """The reads that hold the look-up of an assignment's delivery message, each in one order, with its values."""
    order = " ORDER BY a.assignment_id"
    return (
        (f"SELECT a.assignment_id, {_DELIVERY_MSG} FROM assignments a" + order, ()),
        (TASK_STATUS_SQL + order, ()),
        (ATTENTION_ARMS_SQL + order, attention_arms_params("2026-09-05T00:00:00Z")),
    )


def test_the_board_reads_the_same_rows_with_the_task_index_named(conn):
    """Naming the index changes how the delivery message is found, never which one."""
    older, newest, legacy = "msg_" + "1" * 32, "msg_" + "2" * 32, "msg_" + "9" * 32
    _task(conn, "wi_sent")
    _assignment(conn, "asg_before", "wi_sent")
    _assignment(conn, "asg_now", "wi_sent")
    _delivery_message(conn, older, "wi_sent", "asg_now")
    _transmission(conn, older, "pane_submitted", 1)
    _delivery_message(conn, newest, "wi_sent", "asg_now")
    _transmission(conn, newest, "failed", 1)
    # Newer rows that are not that assignment's delivery, the last one with no task.
    _delivery_message(conn, "msg_" + "3" * 32, "wi_sent", "asg_before")
    _delivery_message(conn, "msg_" + "4" * 32, "wi_sent", "asg_now", recipient_uid="actor_other")
    _delivery_message(conn, "msg_" + "5" * 32, "wi_sent", "asg_now", message_class="report", command_type=None)
    _delivery_message(conn, "msg_" + "6" * 32, "wi_sent", "asg_now", fleet_uid="fleet_b")
    _delivery_message(conn, "msg_" + "7" * 32, None, "asg_now")
    _task(conn, "wi_taskless")
    _assignment(conn, "asg_taskless", "wi_taskless")
    _delivery_message(conn, "msg_" + "8" * 32, None, "asg_taskless")
    _task(conn, "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-1")
    _assignment(conn, "asg_old", "wi_old", emitter="dispatch-task", source_ref="dispatch-log:old-1",
                dispatch_msg_id=legacy)

    assert conn.execute(_board_reads()[0][0]).fetchall() == [
        ("asg_before", "msg_" + "3" * 32), ("asg_now", newest), ("asg_old", legacy), ("asg_taskless", None)]
    for sql, params in _board_reads():
        assert _BY_TASK in sql
        rows = conn.execute(sql, params).fetchall()
        assert rows and rows == conn.execute(sql.replace(_BY_TASK, ""), params).fetchall()


def test_the_board_looks_a_delivery_message_up_by_its_task(conn):
    """Without planner statistics SQLite reads the fleet's messages for it, newest first, unless the index is named."""
    for sql, params in _board_reads():
        # A message read by its own ID is another read, and not the look-up.
        steps = [step for step in plan_steps(conn, sql, params, "c") if "(msg_id=?)" not in step]
        assert steps and all("idx_intents_work_item" in step for step in steps), steps


@pytest.mark.parametrize("schema", [1, 9, 14])
def test_batched_board_first_pages_equal_individual_pages(schema):
    from contextlib import closing
    from claudlobby.plane.migrations import _migration_files

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        for version, script in _migration_files():
            if version <= schema:
                conn.executescript(script)
        for n in range(205):
            _task(conn, f"wi_a_{n:03}")
        for n in range(3):
            _task(conn, f"wi_b_{n}", fleet_uid="fleet_b")
        expected = {uid: task_queries.task_board_candidates(conn, fleet_uid=uid)
                    for uid in ("fleet_a", "fleet_b", "fleet_empty")}
        assert task_queries.task_board_candidate_pages(conn, fleet_uids=expected) == expected
        assert task_queries.task_board_candidate_pages(conn, fleet_uids=[]) == {}
        assert task_queries.task_board_candidate_pages(conn, fleet_uids=["fleet_a", "fleet_a"]) == {"fleet_a": expected["fleet_a"]}
        # Its tokens are real existing board cursors, not a second paging protocol.
        older, token = task_queries.task_board_candidates(conn, fleet_uid="fleet_a", cursor=expected["fleet_a"][1])
        assert len(older) == 5 and token is None
        # A subsequent call sees new admissions: no retained request cache.
        _task(conn, "wi_new_admission")
        refreshed = task_queries.task_board_candidate_pages(conn, fleet_uids=expected)
        assert refreshed["fleet_a"] != expected["fleet_a"]
        assert refreshed["fleet_a"] == task_queries.task_board_candidates(conn, fleet_uid="fleet_a")
