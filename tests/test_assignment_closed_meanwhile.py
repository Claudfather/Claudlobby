"""The expiry sweep closes an assignment while a command on it is under way (#4141).

The sweep doesn't take the task's lock, so it can write between a command's own check and the
command's write. Every command that acts on an assignment therefore checks again under the plane's
write lock. Whichever of the two writes first wins, and the other one records nothing. Both orders
stand still at one fixed point here: a command after it has frozen its request, the sweep after it
has made its plan. Nothing sleeps.
"""
from dataclasses import replace
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks
from claudlobby.plane import emit_api
from claudlobby.plane.expiry import ExpiryChanged, expirable, expired_events, require_expirable
from claudlobby.report_payload import ReportPayload
from claudlobby.task_queries import show_assignment, show_task
from tests.test_task_operations import _receipt, estate  # noqa: F401 — private real-Plane fixture

EXPIRED = "this assignment was closed just now, because its deadline passed long ago; "
AGAIN = "the task is back in the queue: ask your manager to assign it again"
#: What each command says when the expiry was faster, after EXPIRED.
INSTEAD = {
    "accept": "nothing was accepted, and " + AGAIN,
    "progress": "your report was not recorded, and " + AGAIN,
    "block": "your report was not recorded, and " + AGAIN,
    "return": "nothing was returned, and the task is back in the queue already",
    "complete": "nothing was recorded: report the finished work to your manager without the assignment",
    "fail": "nothing was recorded, and the task is back in the queue: tell your manager what failed,"
            " without the assignment",
    "reassign": "nothing was reassigned, and the task is back in the queue: assign it again",
    "reschedule": "its deadline was not moved, and the task is back in the queue: assign it again with"
                  " the new deadline",
}
REPORTS = {"progress", "block", "return", "complete", "fail"}
#: The state that each command leaves the task in when it writes first.
AFTER = {"accept": "active", "progress": "active", "block": "blocked", "return": "queued",
         "complete": "completed", "fail": "failed", "reassign": "assigned", "reschedule": "assigned"}


def _overdue(ctx):
    task = tasks.admit(ctx, str(uuid4()), title="Waited too long")
    return tasks.assign(ctx, str(uuid4()), task.task_id, bot_id="worker", expected_by="2026-09-01T00:00:00Z")


def _ask(ctx, command, routed, request):
    worker, aid = replace(ctx, caller=ctx.bots["worker"]), routed.assignment_id
    if command == "accept":
        return tasks.accept(worker, request, aid)
    if command == "progress":
        return tasks.progress(worker, request, aid, ReportPayload("progress", summary="Half done"))
    if command == "block":
        return tasks.block(worker, request, aid, ReportPayload("blocked", reason="Needs an answer"))
    if command == "return":
        return tasks.return_assignment(worker, request, aid, ReportPayload("blocked", reason="Not mine to do"))
    if command == "complete":
        return tasks.complete(worker, request, aid, ReportPayload("completed", summary="Finished"))
    if command == "fail":
        return tasks.fail(worker, request, aid, ReportPayload("failed", reason="Cannot be done"))
    if command == "reassign":
        return tasks.reassign(ctx, request, routed.task_id, bot_id="other", reason="Needs a specialist")
    if command == "reschedule":
        return tasks.reschedule(ctx, request, aid, expected_by="2099-01-01T00:00:00Z", reason="Waits for the owner")
    return tasks.withdraw(ctx, request, routed.task_id, reason="No longer wanted")


def _sweep(ctx, conn):
    """The sweep up to its plan; the call that it returns writes the plan down."""
    now = datetime.now(timezone.utc)
    plan = expirable(conn, now=now, after_days=0)
    assert len(plan.rows) == 1
    return lambda: emit_api.emit_batch(
        ctx.root, expired_events(plan, now=now, after_days=0), require_commit=True,
        precondition=lambda write: require_expirable(write, plan, now=now, after_days=0))


def _before_the_write(monkeypatch, act):
    """Run *act* once, when a command has made its check and frozen its request, and has written nothing."""
    real, waiting = tasks._prepare, [act]

    def prepared(*args, **kwargs):
        receipt = real(*args, **kwargs)
        if waiting:
            waiting.pop()()
        return receipt

    monkeypatch.setattr(tasks, "_prepare", prepared)


def _rows(conn):
    return ([row[0] for row in conn.execute("SELECT event FROM events WHERE kind='task' ORDER BY ingest_seq")],
            conn.execute("SELECT count(*) FROM assignments").fetchone()[0],
            conn.execute("SELECT count(*) FROM communications").fetchone()[0])


@pytest.mark.parametrize("command", INSTEAD)
def test_the_expiry_writes_first(estate, monkeypatch, command):  # noqa: F811
    ctx, conn = estate
    routed, request = _overdue(ctx), str(uuid4())
    _before_the_write(monkeypatch, _sweep(ctx, conn))
    with pytest.raises(tasks.TaskConflictError) as refused:
        _ask(ctx, command, routed, request)
    assert str(refused.value) == EXPIRED + INSTEAD[command] and refused.value.code == "conflict"
    assert _rows(conn) == (["expired"], 1, 0)
    receipt = _receipt(ctx, request)
    assert receipt.stages[0].status == "unrecorded"
    assert [stage.status for stage in receipt.stages[1:]] == ["prepared"] * (command in REPORTS)
    task = show_task(conn, routed.task_id, fleet_uid=ctx.fleet_uid)
    assert task.state == "queued" and task.current_assignment is None
    # The same request once more, and a new one, both get the answer of somebody who comes later.
    for late in (request, str(uuid4())):
        with pytest.raises(tasks.TaskConflictError, match="stale or closed|with a current assignment"):
            _ask(ctx, command, routed, late)
    assert _receipt(ctx, request).stages[0].status == "unrecorded" and _rows(conn) == (["expired"], 1, 0)
    assert tasks.assign(ctx, str(uuid4()), routed.task_id, bot_id="other").task.state == "assigned"


@pytest.mark.parametrize("command", INSTEAD)
def test_the_command_writes_first(estate, command):  # noqa: F811
    ctx, conn = estate
    routed, request = _overdue(ctx), str(uuid4())
    expire = _sweep(ctx, conn)
    done = _ask(ctx, command, routed, request)
    assert done.recording == "committed" and done.task.state == AFTER[command]
    written = _rows(conn)
    with pytest.raises(ExpiryChanged):
        expire()
    assert _rows(conn) == written and "expired" not in written[0]
    assert _ask(ctx, command, routed, request).replayed and _rows(conn) == written
    assert show_task(conn, routed.task_id, fleet_uid=ctx.fleet_uid).state == AFTER[command]


@pytest.mark.parametrize("command", INSTEAD)
def test_a_write_that_can_not_be_proved_stays_unknown(estate, monkeypatch, command):  # noqa: F811
    ctx, conn = estate
    routed, request = _overdue(ctx), str(uuid4())

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(emit_api, "emit_batch", broken)
        with pytest.raises(tasks.TaskRecordingError) as unproved:
            _ask(ctx, command, routed, request)
    assert unproved.value.recording == "unknown" and _receipt(ctx, request).stages[0].status == "unknown"
    assert _ask(ctx, command, routed, request).task.state == AFTER[command]


@pytest.mark.parametrize("event, answer", [
    ("accepted", "assignment is already accepted"),
    ("returned_blocked", "assignment is stale or closed"),
])
def test_another_change_in_between_gets_the_answer_of_today(estate, monkeypatch, event, answer):  # noqa: F811
    """A writer that takes no task lock either, and that isn't the expiry."""
    ctx, conn = estate
    routed, request = _overdue(ctx), str(uuid4())
    _before_the_write(monkeypatch, lambda: emit_api.emit_batch(ctx.root, [{
        "event_type": "task", "emitter": "another-writer", "fleet": ctx.context.fleet.name,
        "payload": {"work_item_id": routed.task_id, "assignment_id": routed.assignment_id, "event": event,
                    "actor": ctx.bots["worker"].alias}}], require_commit=True))
    with pytest.raises(tasks.TaskConflictError) as refused:
        _ask(ctx, "accept", routed, request)
    assert str(refused.value) == answer
    assert _rows(conn)[0] == [event] and _receipt(ctx, request).stages[0].status == "unrecorded"


def test_a_task_that_the_expiry_ends_gets_the_answer_of_today(estate, monkeypatch):  # noqa: F811
    """A task from before the task commands ends with its expired assignment: it is not back in the queue."""
    ctx, conn = estate
    old, manager = SimpleNamespace(task_id="wi_" + "a" * 32, assignment_id="asg_" + "a" * 32), ctx.caller.alias
    emit_api.emit_batch(ctx.root, [
        {"event_type": kind, "emitter": "an-old-writer", "fleet": ctx.context.fleet.name, "payload": payload}
        for kind, payload in (
            ("work_item", {"work_item_id": old.task_id, "title": "Old", "created_by": manager,
                           "workstream_id": "ws-old"}),
            ("assignment", {"assignment_id": old.assignment_id, "work_item_id": old.task_id,
                            "assignee": ctx.bots["worker"].alias, "assigned_by": manager,
                            "expected_by": "2026-09-01T00:00:00Z"}))], require_commit=True)
    _before_the_write(monkeypatch, _sweep(ctx, conn))
    with pytest.raises(tasks.TaskConflictError) as refused:
        _ask(ctx, "accept", old, str(uuid4()))
    assert str(refused.value) == "assignment is stale or closed" and _rows(conn)[0] == ["expired"]


def test_a_withdrawal_needs_no_second_look(estate, monkeypatch):  # noqa: F811
    """An expired assignment leaves its task open, so it can be withdrawn a minute later. A moment later is the same."""
    ctx, conn = estate
    later = _overdue(ctx)
    _sweep(ctx, conn)()
    _ask(ctx, "withdraw", later, str(uuid4()))
    raced, request = _overdue(ctx), str(uuid4())
    _before_the_write(monkeypatch, _sweep(ctx, conn))
    assert _ask(ctx, "withdraw", raced, request).recording == "committed"
    for routed in (later, raced):
        view = show_assignment(conn, routed.assignment_id, fleet_uid=ctx.fleet_uid)
        assert view.task.state == "cancelled" and view.task.terminal_event.assignment_id is None
        assert view.assignment.terminal_event.event == "expired"
