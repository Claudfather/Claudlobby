"""`assignment deliver --when-idle` (#3578): instructions that wait until their worker is free. The screens are made up."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from claudlobby import (application_messages, application_waiting, assignment_delivery, message_operations,
                        operation_context, stop_record, task_operations as tasks, waiting_messages)
from claudlobby.command_result import CommandFailure
from claudlobby.message_payload import MessageBody
from claudlobby.message_transport import NOT_IDLE, SESSION_ABSENT, TransportOutcome
from claudlobby.plane import view
from claudlobby.plane.db import db_file
from claudlobby.report_payload import ReportPayload
from claudlobby.task_queries import read_instructions, show_assignment
from tests.test_message_operations import _manager_delivery, estate  # noqa: F401 (the cheap estate of three bots)
from tests.test_message_when_idle import MINUTE, Desk


def _new():
    return str(uuid4())


class Handover(Desk):
    """The manager hands the bot worker the instructions of an assignment."""

    def __init__(self, found, monkeypatch):
        self.ctx, route, package, self.conn, task, assignment = _manager_delivery(found)
        super().__init__(route, package, monkeypatch)
        self.task_id, self.assignment_id = task.task_id, assignment.assignment_id
        self.worker = replace(self.ctx, caller=self.ctx.bots["worker"])
        self.while_typing, deliver = lambda: None, assignment_delivery.deliver
        monkeypatch.setattr(assignment_delivery, "deliver",
                            lambda *args, transport=None, **options: deliver(*args, transport=self.type, **options))
        monkeypatch.setattr(operation_context, "bind_task_context", lambda *a, **k: self.ctx)

    def type(self, package, destination, *, body, **options):
        self.while_typing()
        outcome = super().type(package, destination, body=body, **options)
        if outcome.status != "failed" and body.startswith("[Claudlobby assignment delivery]"):
            self.typed[-1] = body.split("\n\n", 1)[1]
        return outcome

    def assignment(self):
        return show_assignment(self.conn, self.assignment_id, fleet_uid=self.ctx.fleet_uid).assignment

    def hand(self, text="the brief", *, minutes=120, request_id=None):
        self.request_id = request_id or _new()
        return application_waiting.send_when_free(
            self.route, body=MessageBody(text), request_id=self.request_id, assignment=self.assignment(), minutes=minutes,
            now=lambda: self.time, sleep=self.sleep).data

    def hand_now(self, text="the brief", *, request_id=None, **options):
        """The delivery without the option. It types without the last look at the screen, as before."""
        type_it = self.type
        self.type = lambda *args, idle_only=True, **given: type_it(*args, idle_only=idle_only, **given)
        try:
            return application_messages.deliver_bound_assignment(
                self.ctx, self.route, body=MessageBody(text), request_id=request_id or _new(),
                assignment_id=self.assignment_id, **options).data
        finally:
            self.type = type_it

    def state(self):
        one = self.assignment()
        return read_instructions(self.conn, [one], waiting_messages.message_ids(self.root))[one.assignment_id].state

    def recorded(self):
        return self.conn.execute("SELECT count(*) FROM communications WHERE assignment_id = ?",
                                 (self.assignment_id,)).fetchone()[0]

    def due(self, moment):
        when = moment if isinstance(moment, str) else datetime.fromtimestamp(moment, timezone.utc).isoformat()
        tasks.reschedule(self.ctx, _new(), self.assignment_id, expected_by=when, reason="Waits for a release")


@pytest.fixture
def desk(estate, monkeypatch):  # noqa: F811
    return Handover(estate, monkeypatch)


def test_a_free_worker_gets_its_instructions_at_once(desk):
    assert desk.state() == "none"
    answer = desk.hand()
    assert (answer["delivery"], answer["integrity_verdict"], answer["assignment_id"], answer["task_id"]) == (
        "received", "delivered", desk.assignment_id, desk.task_id)
    assert desk.typed == ["the brief"] and desk.files() == [] == desk.notices


def test_a_busy_worker_gets_them_when_its_turn_is_over_and_only_once(desk):
    desk.turn(True)
    first = desk.hand()
    assert (first["delivery"], first["recording"], first["transport"], first["held_for"], first["waiting_before"]) == (
        "held", "committed", "not_attempted", "idle", 0)
    assert "replaces" not in first and "worker is free" in first["delivery_note"]
    assert desk.state() == "waits" and desk.recorded() == 1 and desk.attempts() == []
    again = desk.hand(request_id=desk.request_id)
    assert {key: again[key] for key in first if key != "replayed"} == {key: first[key] for key in first if key != "replayed"}
    for options in ({}, {"retry_uncertain": True}):
        assert desk.hand_now(request_id=desk.request_id, **options)["delivery"] == "held"
    assert desk.minute() == [] == desk.typed == desk.attempts(), "a look is no attempt"
    desk.turn(False)
    assert desk.minute() == [f"{first['message_id']} to worker: in"]
    assert desk.typed == ["the brief"] and desk.files() == [] == desk.notices
    desk.turn(False)
    assert desk.minute() == [] and len(desk.typed) == 1
    last = desk.hand(request_id=desk.request_id)
    assert (last["delivery"], desk.recorded(), len(desk.typed)) == ("received", 1, 1)


def test_messages_and_instructions_wait_in_one_line(desk):
    desk.turn(True)
    desk.send("a message")
    desk.time += 1
    assert desk.hand()["waiting_before"] == 1
    for typed in (1, 2):
        desk.turn(False)
        assert len(desk.minute()) == 1 and len(desk.typed) == typed
    assert desk.typed[1] == "the brief"


@pytest.mark.parametrize("busy", ["starting", "compacting"])
def test_a_notice_to_a_busy_sender_leaves_time_for_the_workers_second_look(desk, monkeypatch, busy):
    desk.turn(True)
    desk.send("old message", minutes=1)
    desk.time += MINUTE
    desk.sender_takes_it = False
    desk.minute()
    notice, = desk.files()
    original = notice.read_bytes()
    instructions = desk.hand(minutes=1)
    desk.turn(False)
    manager = desk.route.manager_destination

    def blocked(*args, **kwargs):
        desk.sleep(MINUTE)  # Transport would wait longer than the watcher's 55 seconds.
        return desk.notice(*args, **kwargs)

    with monkeypatch.context() as held:
        held.setattr("claudlobby.message_context._transport",
                     lambda context, bot: manager if bot == "manager" else desk.route.peer_destination)
        held.setattr("claudlobby.turn_marks.still_starting",
                     lambda root, socket, bot: busy == "starting" and bot == manager.session)
        held.setattr("claudlobby.message_transport.compaction_lease",
                     lambda package, dest: 120 if busy == "compacting" and dest == manager else None)
        held.setattr("claudlobby.system_notice.attempt", blocked)
        assert desk.minute() == [f"{instructions['message_id']} to worker: in"]
    assert desk.typed == ["the brief"] and desk.told_as == [None] and notice.read_bytes() == original
    desk.sender_takes_it = True
    desk.minute()
    assert desk.told_as == [None, "notice 1"] and len(desk.notices) == 1 and desk.files() == []


ENDS = {
    "withdrawn": lambda desk: tasks.withdraw(desk.ctx, _new(), desk.task_id, reason="Not needed"),
    "reassigned": lambda desk: tasks.reassign(desk.ctx, _new(), desk.task_id, bot_id="caller", reason="Free sooner"),
    "returned": lambda desk: tasks.return_assignment(desk.worker, _new(), desk.assignment_id,
                                                     ReportPayload("blocked", reason="Not mine")),
    "completed": lambda desk: tasks.complete(desk.worker, _new(), desk.assignment_id,
                                             ReportPayload("completed", summary="Was done already")),
    "failed": lambda desk: tasks.fail(desk.worker, _new(), desk.assignment_id, ReportPayload("failed", reason="Not possible")),
}


@pytest.mark.parametrize("how", ENDS)
def test_the_wait_ends_with_its_assignment_and_the_manager_is_told_why(desk, how):
    desk.turn(True)
    answer = desk.hand()
    ENDS[how](desk)
    why = "its assignment failed" if how == "failed" else f"its assignment was {how}"
    assert desk.minute() == [f"{answer['message_id']} to worker: ended"], "while the worker is still in its turn"
    assert desk.attempts() == [("failed", why)] and desk.state() == "not_in"
    (bot, text), = desk.notices
    assert bot == "manager" and text == (
        f"Your message {answer['message_id']} to example/worker with the instructions of assignment {desk.assignment_id} "
        f"did not go in: {why}. Nothing was typed, and it is not tried again.")
    desk.turn(False)
    assert desk.minute() == [] == desk.typed == desk.files() and len(desk.notices) == 1


def test_a_worker_that_was_taken_off_the_team_ends_the_wait(desk):
    desk.turn(True)
    desk.hand()
    del desk.route.selected.fleet.bots["worker"]
    assert len(desk.minute()) == 1 and desk.attempts() == [("failed", "worker isn't on the team any more")]
    assert len(desk.notices) == 1 and desk.typed == desk.files() == []


def test_a_stop_of_the_worker_ends_the_wait(desk):
    desk.turn(True)
    desk.hand()
    stop_record.write_stop(desk.data.parent, by="bot:example/manager", reason=None, request_id=_new())
    assert len(desk.minute()) == 1 and desk.attempts() == [("failed", "worker was stopped")]
    assert len(desk.notices) == 1 and desk.typed == []
    with pytest.raises(CommandFailure, match="worker is stopped"):
        desk.hand()


GOES_ON = {
    "accepted": lambda desk: tasks.accept(desk.worker, _new(), desk.assignment_id),
    "progress": lambda desk: tasks.progress(desk.worker, _new(), desk.assignment_id, ReportPayload("progress", summary="Begun")),
    "blocked": lambda desk: tasks.block(desk.worker, _new(), desk.assignment_id, ReportPayload("blocked", reason="Waits")),
    "another deadline": lambda desk: desk.due(desk.time + 90 * MINUTE),
}


@pytest.mark.parametrize("what", GOES_ON)
def test_the_wait_goes_on_while_the_assignment_is_the_workers(desk, what):
    desk.turn(True)
    desk.hand()
    GOES_ON[what](desk)
    assert desk.minute() == [] == desk.notices and desk.state() == "waits"
    desk.turn(False)
    assert len(desk.minute()) == 1 and desk.typed == ["the brief"]


@pytest.mark.parametrize("waits", [True, False])
def test_newer_instructions_take_the_place_of_those_that_wait(desk, waits):
    """With the option or without it. The new answer names the message that it replaces, and nobody else is told."""
    desk.turn(True)
    first, first_request = desk.hand("the first"), desk.request_id
    desk.time += 1
    second = desk.hand("the second") if waits else desk.hand_now("the second")
    assert second["replaces"] == first["message_id"] and second["delivery"] == ("held" if waits else "received")
    if waits:
        assert first["message_id"] in second["delivery_note"]
    desk.turn(True)
    assert desk.minute() == [f"{first['message_id']} to worker: ended"]
    assert desk.attempts(first_request) == [("failed", assignment_delivery.REPLACED)]
    assert desk.state() == ("waits" if waits else "typed"), "the newest delivery counts"
    desk.turn(False)
    desk.minute()
    assert desk.typed == ["the second"] and desk.notices == [] == desk.files()
    assert "replaces" not in desk.hand_now("the third")


def test_newer_instructions_that_do_not_go_in_end_the_waiting_ones_too_and_the_answer_says_so(desk):
    """The older text is out of date as soon as newer instructions are on record. So the worker has neither."""
    desk.turn(True)
    first, first_request = desk.hand("the first"), desk.request_id
    desk.time += 1
    desk.answers = [TransportOutcome("failed", reason=SESSION_ABSENT)] * 2
    with pytest.raises(CommandFailure) as refused:
        desk.hand_now("the second")
    assert refused.value.data["replaces"] == first["message_id"]
    assert str(refused.value).endswith(f"Neither these instructions nor the older ones that waited ({first['message_id']}) go in, "
                                       "so deliver these again once the cause is gone")
    desk.turn(False)
    assert desk.minute() == [f"{first['message_id']} to worker: ended"]
    assert desk.attempts(first_request) == [("failed", assignment_delivery.REPLACED)]
    assert desk.minute() == [] == desk.typed == desk.notices == desk.files()
    with pytest.raises(CommandFailure) as alone:
        desk.hand_now("the third")
    assert "Neither" not in str(alone.value), "nothing waited"


@pytest.mark.parametrize("cause", ["refused", "raises"])
@pytest.mark.parametrize("what", ["send", "hand"])
def test_the_cause_of_a_first_try_that_typed_nothing_is_logged(desk, monkeypatch, capsys, what, cause):
    """For a message and for instructions. The answer says only that they wait."""
    def texts_are_no_longer_kept():
        for owner in (message_operations, assignment_delivery):
            monkeypatch.setattr(owner, "_load_capture_config", lambda root: {"example": "metadata"})

    if cause == "refused":
        desk.answers = [TransportOutcome("failed", reason=NOT_IDLE["taken"])]
    else:
        desk.each_second = texts_are_no_longer_kept
    answer = getattr(desk, what)()
    assert answer["delivery"] == "held" and desk.typed == []
    line, = capsys.readouterr().err.splitlines()
    assert line.startswith(f"waiting-messages: {answer['message_id']}: the command's own try typed nothing: ")
    assert (NOT_IDLE["taken"] if cause == "refused" else "capture policy") in line


def test_a_copy_whose_command_has_not_recorded_it_yet_is_not_replaced(desk, monkeypatch):
    """It comes before the record. An older delivery on record is not newer than it."""
    desk.hand("the first")
    desk.turn(True)
    with monkeypatch.context() as killed:
        killed.setattr(assignment_delivery, "_record", _killed)
        with pytest.raises(KeyboardInterrupt):
            desk.hand("the second")
    assert desk.recorded() == 1 and desk.minute() == [] and len(desk.files()) == 1
    desk.turn(False)
    assert len(desk.minute()) == 1 and desk.typed == ["the first", "the second"] and desk.recorded() == 2


@pytest.mark.parametrize("second", ["waits", "went in"])
def test_instructions_that_never_got_on_record_do_not_follow_newer_ones(desk, monkeypatch, second):
    """Their command was killed after the copy, and the manager sent newer ones under a new request."""
    desk.turn(True)
    with monkeypatch.context() as killed:
        killed.setattr(assignment_delivery, "_record", _killed)
        with pytest.raises(KeyboardInterrupt):
            desk.hand("the first")
    desk.time += 1
    assert (desk.hand("the second") if second == "waits" else desk.hand_now("the second"))["delivery"] in ("held", "received")
    desk.turn(False)
    desk.minute()
    desk.turn(False)
    desk.minute()
    assert desk.typed == ["the second"] and desk.recorded() == 1 and desk.files() == [] == desk.notices


def _killed(*_args, **_options):
    raise KeyboardInterrupt


def test_a_command_killed_before_its_request_exists_tells_its_sender_or_starts_again(desk, monkeypatch):
    desk.turn(True)
    for again in (True, False):
        with monkeypatch.context() as killed:
            killed.setattr("claudlobby.request_receipts.RequestStore.prepare", _killed)
            with pytest.raises(KeyboardInterrupt):
                desk.hand()
        assert desk.recorded() == (0 if again else 1) and len(desk.files()) == 1
        if again:
            assert desk.hand(request_id=desk.request_id)["delivery"] == "held" and len(desk.files()) == 1
            desk.turn(False)
            assert len(desk.minute()) == 1 == len(desk.typed)
    desk.turn(False)
    desk.time += 2 * MINUTE
    assert len(desk.minute()) == 1 == len(desk.typed)
    (_bot, text), = desk.notices
    assert "its command ended before the message was on record" in text and desk.files() == []


@pytest.mark.parametrize("arrives", [True, False])
def test_after_an_attempt_that_was_cut_off_they_are_never_typed_again(desk, arrives):
    desk.turn(True)
    desk.hand()
    desk.turn(False)
    desk.while_typing = lambda: desk.typed.append("half of it")
    desk.answers, desk.arrives = [KeyboardInterrupt()], arrives
    with pytest.raises(KeyboardInterrupt):
        desk.minute()
    desk.while_typing = lambda: None
    desk.turn(False)
    assert len(desk.minute()) == 1 and desk.typed == ["half of it"] and desk.files() == []
    assert len(desk.notices) == (0 if arrives else 1)
    if not arrives:
        assert "may have been typed" in desk.notices[0][1] and "message receipt" in desk.notices[0][1]


def test_an_end_between_the_two_looks_at_the_screen_is_seen_before_anything_is_typed(desk):
    desk.turn(True)
    desk.hand()
    desk.turn(False)
    looks = []

    def withdrawn():
        looks.append(desk.looks)
        if len(looks) == 1:
            ENDS["withdrawn"](desk)

    desk.each_second = withdrawn
    assert len(desk.minute()) == 1 and looks[0] == 1 and desk.typed == []
    assert desk.attempts() == [("failed", "its assignment was withdrawn")] and len(desk.notices) == 1


def test_nobody_changes_the_task_while_its_instructions_are_typed(desk):
    """A worker is never handed a brief whose assignment ended a moment before."""
    refused = []

    def withdraw():
        with pytest.raises(tasks.TaskConflictError, match="already being changed") as busy:
            ENDS["withdrawn"](desk)
        refused.append(busy)

    desk.turn(True)
    desk.hand()
    desk.turn(False)
    desk.while_typing = withdraw
    assert len(desk.minute()) == 1 == len(refused) == len(desk.typed)
    ENDS["withdrawn"](desk)


def test_a_task_that_is_being_changed_only_delays_the_instructions(desk, monkeypatch, capsys):
    desk.turn(True)
    desk.hand()
    desk.turn(False)
    with monkeypatch.context() as busy:
        busy.setattr(assignment_delivery, "_locked_task", _busy)
        assert desk.minute() == [] == desk.typed == desk.notices and len(desk.files()) == 1
    assert "task is already being changed" in capsys.readouterr().err
    assert len(desk.minute()) == 1 == len(desk.typed)


def _busy(store, task_id):
    raise tasks.TaskConflictError("task is already being changed")


def test_the_wait_ends_at_the_assignments_deadline_which_can_move(desk):
    desk.due(desk.time + 10 * MINUTE)
    desk.turn(True)
    answer = desk.hand()
    desk.due(desk.time + 30 * MINUTE)
    desk.time += 20 * MINUTE
    assert desk.minute() == [], "the moved deadline counts"
    desk.time += 10 * MINUTE
    assert desk.minute() == [f"{answer['message_id']} to worker: ended"]
    assert desk.attempts() == [("failed", "the deadline of its assignment passed")] and desk.typed == []
    (_bot, text), = desk.notices
    assert text.endswith("it is not tried again. Move the deadline with claudlobby assignment reschedule and deliver the "
                         "instructions again, or reassign the task.")


def test_a_deadline_that_passes_after_the_look_is_seen_before_anything_is_typed(desk):
    """The look's clock is an hour behind here. The delivery reads its own."""
    desk.turn(True)
    desk.hand()
    desk.due(desk.time - 30 * MINUTE)
    desk.time -= 60 * MINUTE
    desk.turn(False)
    assert len(desk.minute()) == 1 and desk.typed == []
    assert desk.attempts() == [("failed", "the deadline of its assignment passed")]


def test_the_board_says_that_they_wait_and_takes_no_refused_try_for_a_failed_send(desk):
    """On the card, on the task's own page and in the count of what needs a look."""
    def board():
        with closing(view._ro_conn(db_file(desk.root))) as conn:
            card, = view._query_tasks(conn, "example", root=desk.root)["tasks"]
            page = view._fetch_task_detail(conn, desk.task_id, "example", root=desk.root)["task"]
            count = view._query_tasks(conn, "example", root=desk.root, summary_only=True)["attention_count"]
        return {(one["current_assignment"]["instructions_state"], *one["attention_reason"]) for one in (card, page)}, count

    desk.turn(True)
    desk.hand()
    assert board() == ({("waits",)}, 0)
    desk.turn(False)
    desk.answers = [TransportOutcome("failed", reason=NOT_IDLE["busy"])]
    assert len(desk.minute()) == 1 and desk.typed == [] and [state for state, _ in desk.attempts()] == ["failed"]
    assert board() == ({("waits",)}, 0)
    stop_record.write_stop(desk.data.parent, by="bot:example/manager", reason=None, request_id=_new())
    assert len(desk.minute()) == 1
    assert board() == ({("not_in", "send_failed")}, 1), "they do not wait any more"


def test_instructions_whose_deadline_has_passed_are_refused_and_leave_no_trace(desk):
    desk.due(desk.time - MINUTE)
    with pytest.raises(CommandFailure, match="deadline has passed. Nothing was recorded or sent") as refused:
        desk.hand()
    assert "assignment reschedule" in refused.value.error.hint
    assert desk.recorded() == 0 and desk.files() == [] == desk.typed
    desk.due("none")
    assert desk.hand()["delivery"] == "received", "an open end is no deadline"


def test_a_closed_assignment_is_refused_as_without_the_option(desk):
    ENDS["withdrawn"](desk)
    with pytest.raises(tasks.TaskConflictError, match="stale, closed"):
        desk.hand()
    assert desk.files() == [] and desk.recorded() == 0


def test_a_record_that_cannot_be_read_ends_no_wait(desk, monkeypatch, capsys):
    desk.turn(True)
    desk.hand()
    with monkeypatch.context() as broken:
        broken.setattr(assignment_delivery, "no_longer_wanted", lambda *a, **k: 1 / 0)
        assert desk.minute() == [] == desk.notices and len(desk.files()) == 1
    assert capsys.readouterr().err.count("ZeroDivisionError") == 1, "it is asked once in a minute"
    desk.turn(False)
    assert len(desk.minute()) == 1 == len(desk.typed)


def test_the_copy_names_its_assignment(desk):
    desk.turn(True)
    answer = desk.hand()
    copy, = desk.files()
    kept = json.loads(copy.read_text())
    assert (kept["assignment_id"], kept["message_id"], kept["body"]) == (desk.assignment_id, answer["message_id"], "the brief")
    desk.time += 1
    desk.send()
    assert [("assignment_id" in json.loads(path.read_text())) for path in sorted(desk.files())] == [True, False]


def test_the_plain_delivery_still_types_into_a_worker_that_is_in_its_turn(desk):
    desk.turn(True)
    desk.at_rest = False
    answer = desk.hand_now()
    assert (answer["delivery"], answer["transport"], desk.typed) == ("received", "submitted", ["the brief"])
    assert "replaces" not in answer and message_operations.waiting_messages.message_ids(desk.root) == frozenset()


def test_a_deadline_is_read_with_its_own_time_zone(desk):
    east = timezone(timedelta(hours=9))
    desk.due(datetime.fromtimestamp(desk.time + 10 * MINUTE, east).isoformat())
    desk.turn(True)
    desk.hand()
    desk.time += 9 * MINUTE
    assert desk.minute() == [] and len(desk.files()) == 1
