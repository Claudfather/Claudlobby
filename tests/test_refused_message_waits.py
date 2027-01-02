"""A message whose recipient's input box does not take it waits for the box (#2842). The team and its screens are made up."""

from dataclasses import replace
import os
import time
from uuid import uuid4

import pytest

from claudlobby import (application_messages, application_waiting, assignment_delivery, message_transport,
                        planned_restart, stop_record, task_operations as tasks, waiting_messages)
from claudlobby.command_result import CommandFailure
from claudlobby.commands import message_write
from claudlobby.message_payload import MessageBody
from claudlobby.message_transport import COMPACTING, SESSION_ABSENT, TransportOutcome
from tests.test_delivery_when_idle import Handover
from tests.test_message_operations import estate  # noqa: F401 (the cheap estate of three bots)
from tests.test_message_when_idle import MINUTE
from tests.test_planned_restart import _update

HELD = "recipient input already held text; nothing was sent"
MENU = "recipient pane showed a menu; nothing was sent"
PASSING = [HELD, MENU, COMPACTING, "recipient pane could not be read; nothing was sent",
           "recipient pane was in tmux copy mode with a client attached; nothing was sent",
           "recipient pane stayed in a tmux mode after a cancel; nothing was sent"]


class Box(Handover):
    """The lead writes to the bot worker with a plain send. ``place`` is what the worker's screen offers a message."""

    def __init__(self, found, monkeypatch):
        super().__init__(found, monkeypatch)
        self.place, self.compacting, self.into_a_free_bot_only = "empty", None, []
        monkeypatch.setattr(message_transport, "place_for_a_message", lambda *a, **k: self.place)
        monkeypatch.setattr(message_transport, "compaction_lease", lambda *a, **k: self.compacting)

    def type(self, package, destination, *, body, idle_only=False, **options):
        self.into_a_free_bot_only.append(idle_only)
        outcome = super().type(package, destination, idle_only=True, body=body, **options)
        if outcome.status != "failed":
            self.typed[-1] = body.split("\n\n", 1)[1]
        return outcome

    def say(self, text="a note", *, request_id=None, route=None, **options):
        self.request_id = request_id or str(uuid4())
        mine, self.route = self.route, route or self.route
        try:
            return application_messages.deliver_bound_message(
                self.route, body=MessageBody(text), request_id=self.request_id, **options).data
        finally:
            self.route = mine

    def deliver(self, text="the brief", *, request_id=None, **options):
        """The instructions of the worker's assignment, without --when-idle."""
        self.request_id = request_id or str(uuid4())
        return application_messages.deliver_bound_assignment(
            self.ctx, self.route, body=MessageBody(text), request_id=self.request_id, assignment_id=self.assignment_id,
            **options).data

    def refused(self, text="a note", *, reason=HELD, how="say", **options):
        """The worker's screen takes nothing now, and stays so."""
        self.place, self.answers = "held", [TransportOutcome("failed", reason=reason)]
        return getattr(self, how)(text, **options)


@pytest.fixture
def desk(estate, monkeypatch):  # noqa: F811
    return Box(estate, monkeypatch)


@pytest.mark.parametrize("reason", PASSING)
def test_a_refused_message_waits_and_goes_in_once_as_soon_as_the_box_takes_it(desk, reason):
    """Also in the middle of a turn, as an ordinary message does."""
    desk.turn(True)
    first = desk.refused(reason=reason)
    assert (first["delivery"], first["held_for"], first["recording"], first["waiting_before"]) == ("held", "box", "committed", 0)
    assert (first["transport"], first["transport_reason"]) == ("failed", reason)
    assert abs(waiting_messages.datetime.fromisoformat(first["held_until"]).timestamp() - time.time() - 120 * MINUTE) < 30
    assert desk.minute() == [] and desk.attempts() == [("failed", reason)], "a look is no attempt"
    desk.place = "empty"
    assert desk.minute() == [f"{first['message_id']} to worker: in"]
    assert desk.typed == ["a note"] and desk.into_a_free_bot_only == [False, False]
    assert desk.minute() == [] == desk.notices == desk.files()
    last = desk.say(request_id=desk.request_id)
    assert (last["delivery"], last["message_id"], len(desk.typed)) == ("received", first["message_id"], 1)


def test_the_answer_says_that_it_waits_and_why(desk):
    """In JSON and in words: the exit is 0, so the answer itself must tell it from a message that is in."""
    data = desk.refused(reason=MENU)
    assert data["delivery_note"].startswith(
        f"{MENU}, so this message waits until worker's input box takes it, at the latest until ")
    words = message_write._answer(application_messages.ApplicationOutcome(data)).lines
    assert words == (f"{data['message_id']}\trecording=committed\tdelivery=held",
                     f"{data['delivery_note']}. Do not resend it or escalate.")


@pytest.mark.parametrize("again", [{}, {"retry_uncertain": True}])
def test_the_same_request_types_nothing_while_its_message_waits(desk, again):
    first = desk.refused()
    desk.place = "empty"
    answer = desk.say(request_id=desk.request_id, **again)
    assert {key: answer[key] for key in ("delivery", "held_for", "held_until", "message_id")} == {
        key: first[key] for key in ("delivery", "held_for", "held_until", "message_id")}
    assert answer["delivery_note"].startswith("this message waits until worker's input box takes it, at the latest until ")
    assert desk.typed == [] and desk.copies() == ["a note"] and len(desk.attempts()) == 1
    assert len(desk.minute()) == 1 == len(desk.typed)


def test_it_waits_while_the_box_takes_nothing(desk, monkeypatch):
    first = desk.refused()
    starting = desk.root / "state/pane-send/socket-worker--worker.starting"
    starting.parent.mkdir(parents=True, exist_ok=True)
    update = str(uuid4())
    _update(desk.root, update)
    for place in ("held", "menu", "none", "unknown"):
        desk.place = place
        assert desk.minute() == [], place
    desk.place, desk.compacting = "empty", 30.0
    assert desk.minute() == [], "a compaction"
    desk.compacting = None
    starting.write_text(str(os.getpid()))
    assert desk.minute() == [], "a start that has its own first input to type"
    starting.unlink()
    planned_restart.write_marker(desk.data.parent, request_id=update, reason="update")
    assert desk.minute() == [], "an update restarts it"
    planned_restart.clear_marker(desk.data.parent)
    with monkeypatch.context() as asked:
        asked.setattr(application_waiting.stop_request, "on_record", lambda root, bot_dir: "a stop")
        assert desk.minute() == [], "a stop on record"
    assert len(desk.attempts()) == 1 and desk.typed == [] == desk.notices, "a look is no attempt"
    assert desk.minute() == [f"{first['message_id']} to worker: in"]


def test_a_box_that_fills_again_at_the_last_moment_gets_one_attempt_a_minute(desk):
    """Each attempt goes on record, so they must stay few."""
    desk.refused()
    desk.place, desk.answers = "empty", [TransportOutcome("failed", reason=HELD)] * 99
    for minutes in (1, 2, 3):
        said, = desk.minute()
        assert said.endswith("waits") and desk.attempts() == [("failed", HELD)] * (minutes + 1)
    assert desk.copies() == ["a note"] and desk.typed == [] == desk.notices


def test_a_refused_message_goes_in_before_those_that_wait_for_a_free_bot(desk):
    desk.turn(True)
    idle = desk.send("when you are free")
    desk.time += 1
    first, second = desk.refused("first"), desk.say("second")
    assert [one["waiting_before"] for one in (idle, first, second)] == [0, 0, 1]
    assert waiting_messages.standing(desk.root, idle["message_id"])["waiting_before"] == 2, "as it stands now"
    desk.place = "empty"
    assert desk.minute() == [f"{one['message_id']} to worker: in" for one in (first, second)]
    assert desk.typed == ["first", "second"] and desk.copies() == ["when you are free"]
    desk.turn(False)
    assert desk.minute() == [f"{idle['message_id']} to worker: in"] and desk.into_a_free_bot_only[-1] is True


def test_a_later_message_of_the_same_sender_goes_in_behind_it(desk, estate):  # noqa: F811
    """The box may be empty again before the framework looks: "stop" must not go in before "start"."""
    start = desk.refused("start")
    desk.place = "empty"
    stop = desk.say("stop")
    assert (stop["delivery"], stop["held_for"], stop["waiting_before"], stop["transport"]) == ("held", "box", 1, "not_attempted")
    assert desk.typed == [] == desk.attempts(), "nothing was tried for it"
    others = desk.say("from another bot", route=estate[0])
    assert others["delivery"] == "received" and desk.typed == ["from another bot"], "nobody else waits behind it"
    assert desk.minute() == [f"{one['message_id']} to worker: in" for one in (start, stop)]
    assert desk.typed[1:] == ["start", "stop"] and desk.say("next")["delivery"] == "received"


def _breaks_off_once(desk, monkeypatch, one, ways=()):
    """What a try of this message needs can't be read for a moment. ``ways`` are the routes of other senders' messages."""
    breaks = [OSError("not readable now")]

    def way(root, package, item, resolve=None):
        if item["message_id"] == one["message_id"] and breaks:
            raise breaks.pop()
        return dict(ways).get(item["message_id"], desk.route)

    monkeypatch.setattr(planned_restart, "route_again", way)


def test_a_try_that_breaks_off_keeps_its_senders_later_messages_behind_it(desk, estate, monkeypatch):  # noqa: F811
    """The others go on, but "stop" must not go in before "start"."""
    start, stop = desk.refused("start"), desk.say("stop")
    others = desk.refused("from another bot", route=estate[0])
    _breaks_off_once(desk, monkeypatch, start, {others["message_id"]: estate[0]})
    desk.place = "empty"
    assert desk.minute() == [f"{others['message_id']} to worker: in"] and desk.typed == ["from another bot"]
    assert desk.minute() == [f"{one['message_id']} to worker: in" for one in (start, stop)]
    assert desk.typed[1:] == ["start", "stop"]


def test_a_free_bot_gets_nothing_of_a_sender_whose_try_broke_off_either(desk, monkeypatch):
    start, stop = desk.refused("start"), desk.say("stop")
    desk.time = time.time()
    idle = desk.send("when you are free")
    assert idle["waiting_before"] == 2
    _breaks_off_once(desk, monkeypatch, start)
    desk.place = "empty"
    assert desk.minute() == [] == desk.typed
    assert desk.minute() == [f"{one['message_id']} to worker: in" for one in (start, stop)]
    assert desk.typed == ["start", "stop"] and desk.copies() == ["when you are free"]
    desk.turn(False)
    assert desk.minute() == [f"{idle['message_id']} to worker: in"]


def test_a_later_message_goes_in_now_where_nothing_would_deliver_it_later(desk):
    desk.refused("start")
    os.utime(desk.data / ".observed", (time.time() - 11 * MINUTE,) * 2)
    assert desk.say("stop")["delivery"] == "received" and desk.typed == ["stop"]


@pytest.mark.parametrize("reason", [
    SESSION_ABSENT, "a stop is on record for the recipient (see its bot status); nothing was sent",
    "recipient waits at one of Claude's first-use screens (see its bot status); nothing was sent",
    "native process could not be launched"])
def test_what_does_not_pass_by_itself_is_an_error_at_once(desk, reason):
    with pytest.raises(CommandFailure) as error:
        desk.refused(reason=reason)
    assert error.value.error.code == "delivery_failed" and error.value.data["transport_reason"] == reason
    desk.place = "empty"
    assert desk.copies() == [] == desk.minute() == desk.typed


@pytest.mark.parametrize("why", ["keepalive does not look", "no texts are kept", "stopped", "no copy can be written"])
def test_a_message_that_nothing_would_deliver_later_is_an_error_as_before(desk, monkeypatch, why):
    def no_copy(*_args, **_options):
        raise OSError("no space left")

    if why == "keepalive does not look":
        os.utime(desk.data / ".observed", (time.time() - 11 * MINUTE,) * 2)
    elif why == "no texts are kept":
        (desk.root / "state/plane").mkdir(parents=True, exist_ok=True)
        (desk.root / "state/plane/capture.json").write_text('{"*": "metadata"}')
    elif why == "stopped":
        stop_record.write_stop(desk.data.parent, by="bot:example/manager", reason=None, request_id=str(uuid4()))
    else:
        monkeypatch.setattr(waiting_messages, "keep", no_copy)
    with pytest.raises(CommandFailure) as error:
        desk.refused(reason=COMPACTING)
    assert error.value.error.code == "delivery_failed" and "--retry-uncertain" in error.value.error.hint
    assert desk.copies() == [] == desk.files()


def test_a_persons_message_and_a_refusal_during_an_update_go_their_own_ways(desk):
    assert not application_waiting.keep_refused(replace(desk.route, origin=None), HELD, message_id="msg_" + "a" * 32,
                                                body=MessageBody("from a person"), request_id=str(uuid4()))
    update = str(uuid4())
    _update(desk.root, update)
    planned_restart.write_marker(desk.data.parent, request_id=update, reason="update")
    assert "held_for" not in desk.refused(reason=COMPACTING)
    assert desk.copies() == [] and len(planned_restart.held(desk.root)) == 1


def test_one_that_does_not_go_in_ends_at_its_time_and_its_sender_is_told(desk):
    first = desk.refused()
    desk.time += 121 * MINUTE
    assert desk.minute() == [f"{first['message_id']} to worker: ended"]
    (bot, text), = desk.notices
    assert bot == "manager" and f"Your message {first['message_id']} to example/worker did not go in: its time was up." in text
    desk.place = "empty"
    assert desk.minute() == [] == desk.typed == desk.files()


@pytest.mark.parametrize("arrives", [True, False])
def test_after_a_try_that_may_have_typed_it_is_never_typed_again(desk, arrives):
    """The process was killed in the middle of the framework's own try."""
    desk.refused()
    desk.place, desk.answers, desk.arrives = "empty", [KeyboardInterrupt()], arrives
    with pytest.raises(KeyboardInterrupt):
        desk.minute()
    desk.typed.append("half of it")
    said, = desk.minute()
    assert said.endswith("in" if arrives else "unclear") and desk.typed == ["half of it"] and desk.copies() == []
    assert len(desk.notices) == (0 if arrives else 1)
    assert desk.minute() == [] and desk.typed == ["half of it"]


def test_refused_instructions_wait_too_and_go_in_once_as_soon_as_the_box_takes_them(desk):
    desk.turn(True)
    first = desk.refused("the brief", how="deliver")
    assert (first["delivery"], first["held_for"], first["transport"], first["reason"]) == ("held", "box", "failed", HELD)
    assert f"{HELD}, so this message waits until worker's input box takes it" in first["delivery_note"]
    assert "or its assignment's deadline" in first["delivery_note"] and desk.state() == "waits"
    for again in ({}, {"retry_uncertain": True}):
        answer = desk.deliver(request_id=desk.request_id, **again)
        assert (answer["delivery"], answer["held_for"], answer["reason"]) == ("held", "box", None)
    assert desk.minute() == [] == desk.typed and desk.attempts() == [("failed", HELD)], "a look is no attempt"
    desk.place = "empty"
    assert desk.minute() == [f"{first['message_id']} to worker: in"]
    assert desk.typed == ["the brief"] and desk.into_a_free_bot_only == [False, False] and desk.recorded() == 1
    assert desk.minute() == [] == desk.notices == desk.files() and len(desk.typed) == 1


def test_newer_instructions_take_the_place_of_refused_ones(desk):
    first = desk.refused("the first", how="deliver")
    desk.place = "empty"
    second = desk.deliver("the second")
    assert (second["delivery"], second["replaces"]) == ("held", first["message_id"])
    assert desk.minute() == [f"{first['message_id']} to worker: ended", f"{second['message_id']} to worker: in"]
    assert desk.typed == ["the second"] and desk.notices == [] == desk.files()


@pytest.mark.parametrize("kinds", [("deliver", "say"), ("say", "deliver")])
def test_instructions_and_messages_of_one_sender_keep_their_order(desk, kinds):
    first = desk.refused("the first", how=kinds[0])
    desk.place = "empty"
    second = getattr(desk, kinds[1])("the second")
    assert (second["delivery"], second["waiting_before"]) == ("held", 1) and desk.typed == []
    assert desk.minute() == [f"{one['message_id']} to worker: in" for one in (first, second)]
    assert desk.typed == ["the first", "the second"]


def test_refused_instructions_whose_try_is_not_on_record_are_an_error(desk, monkeypatch):
    """Nothing could show later that the try typed nothing, so they could not go in any more."""
    deliver = assignment_delivery.deliver
    monkeypatch.setattr(assignment_delivery, "deliver",
                        lambda *args, **options: replace(deliver(*args, **options), request_persisted=False))
    with pytest.raises(CommandFailure):
        desk.refused("the brief", how="deliver")
    assert desk.copies() == [] == desk.typed


def test_refused_instructions_end_with_their_assignment(desk):
    first = desk.refused("the brief", how="deliver")
    tasks.withdraw(desk.ctx, str(uuid4()), desk.task_id, reason="Done elsewhere")
    desk.place = "empty"
    assert desk.minute() == [f"{first['message_id']} to worker: ended"] and desk.typed == []
    (_bot, text), = desk.notices
    assert "did not go in: its assignment was withdrawn." in text


def test_refused_instructions_past_their_deadline_are_an_error_at_once(desk):
    """The framework types none after their deadline, so their sender must not read that they wait."""
    desk.due(time.time() - MINUTE)
    with pytest.raises(CommandFailure) as error:
        desk.refused("the brief", how="deliver")
    assert error.value.error.code == "delivery_failed" and error.value.data["reason"] == HELD
    assert desk.copies() == [] == desk.files() == desk.typed and desk.state() == "not_in"
    desk.place = "empty"
    assert desk.deliver(request_id=desk.request_id, retry_uncertain=True)["delivery"] == "received"
    assert desk.typed == ["the brief"] and desk.recorded() == 1


def test_instructions_past_their_deadline_go_in_now_and_wait_behind_nothing(desk):
    desk.refused("start")
    desk.due(time.time() - MINUTE)
    desk.place = "empty"
    assert desk.deliver("the brief")["delivery"] == "received" and desk.typed == ["the brief"]


def test_refused_instructions_that_newer_ones_replaced_are_an_error_at_once(desk):
    with pytest.raises(CommandFailure):
        desk.refused("the first", how="deliver", reason=SESSION_ABSENT)
    first, desk.place = desk.request_id, "empty"
    assert desk.deliver("the second")["delivery"] == "received"
    with pytest.raises(CommandFailure) as error:
        desk.refused("the first", how="deliver", request_id=first, retry_uncertain=True)
    assert error.value.error.code == "delivery_failed" and error.value.data["reason"] == HELD
    assert desk.copies() == [] == desk.files() and desk.typed == ["the second"]


def test_instructions_to_a_bot_that_is_down_are_an_error_at_once(desk):
    with pytest.raises(CommandFailure) as error:
        desk.refused("the brief", how="deliver", reason=SESSION_ABSENT)
    assert error.value.error.code == "delivery_failed" and desk.files() == [] and desk.state() == "not_in"
