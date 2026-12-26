"""`message send --when-idle` (#3578): a message that waits until its recipient is free. The screens are made up."""

from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import (active_config, application_messages, application_waiting, message_context, message_operations,
                        message_queries, message_transport, operation_context, planned_restart, stop_record, system_notice,
                        waiting_messages)
from claudlobby.command_result import CommandFailure
from claudlobby.message_payload import MessageBody
from claudlobby.message_queries import ReceiptObservation
from claudlobby.message_transport import NOT_IDLE, SESSION_ABSENT, TransportOutcome
from claudlobby.plane.identity import resolve, resolve_party
from claudlobby.plane.view import WAITS_PHRASE, _mark_held
from tests.conftest import constructed_env
from tests.package_fixtures import source_package
from tests.test_message_operations import _receipt, estate  # noqa: F401 — the cheap estate of three bots
from tests.test_planned_restart import _update

MINUTE = 60


class Desk:
    """The bot caller writes to the bot worker. Only what lies outside this package is made up: the worker's screen, what is
    typed into it and its receipt, and the clock."""

    def __init__(self, route, package, monkeypatch):
        self.route, self.package, self.root = route, package, route.selected.paths.root
        self.data = route.peer_context.paths.bot_runtime("worker") / "data"
        self.data.mkdir(parents=True)
        self.time, self.at_rest, self.looks = time.time(), True, 0
        self.typed, self.notices, self.answers, self.each_second = [], [], [], lambda: None
        self.sender_takes_it, self.told_as = True, []
        self.keepalive_looks()
        send = message_operations.send_message

        def quiet(*args, transport=self.type, **options):
            return send(*args, transport=transport, notify=lambda *a, **k: None, clear=lambda *a, **k: None, **options)

        for owner, name, stand_in in (
                (message_operations, "send_message", quiet), (message_transport, "at_rest", self.look),
                (message_transport, "read_box", lambda *a, **k: "empty" if self.at_rest else "busy"),
                (message_queries, "receipt", self.receipt), (application_messages, "_alert_tiers", lambda route: ({}, True)),
                (operation_context, "bind_task_context", lambda *a, **k: None),
                (active_config, "resolve_active_context", lambda **k: SimpleNamespace(fleet=k["fleet"])),
                (message_context, "_transport", lambda context, bot: route.peer_destination),
                (planned_restart, "route_again", lambda root, package, item, resolve=None: route),
                (system_notice, "attempt", self.notice)):
            monkeypatch.setattr(owner, name, stand_in)

    def keepalive_looks(self):
        (self.data / ".observed").touch()
        os.utime(self.data / ".observed", (self.time, self.time))

    def look(self, package, destination):
        self.looks += 1
        return self.at_rest

    def type(self, package, destination, *, message_id, body, **options):
        """The screen's own look comes first, as in the real send. What goes in starts a turn."""
        assert options["idle_only"] and options["repeatable"], "typed without the last look at the screen"
        outcome = self.answers.pop(0) if self.answers else TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome.status != "failed":
            self.typed.append(body.split("\n")[1] if "\n" in body else body)
            self.turn(True)
        return outcome

    def receipt(self, ctx, message_id, *, destination=None, wait=0):
        verdict = "delivered" if self.typed and self.arrives else "unconfirmed"
        parties = [SimpleNamespace(uid=party.uid, alias=party.alias) for party in (self.route.caller, self.route.peer)]
        return ReceiptObservation(message_id, str(self.root), *parties, "received", verdict,
                                  0 if verdict == "delivered" else 8, None if verdict == "delivered" else "timeout", None)

    arrives = True

    def notice(self, context, bot, text, *, source, again=None, repeatable=False):
        """What the sender is told. While its session takes nothing, the attempt is a failed one."""
        assert repeatable and source == "waiting-messages"
        self.told_as.append(again)
        if not self.sender_takes_it:
            return system_notice.Attempt("failed", again or f"notice {len(self.told_as)}", bot)
        self.notices.append((bot, text))
        return system_notice.Attempt("submitted", again or "notice", bot)

    def files(self):
        """Every file that lies in this team's folder, but for the two locks."""
        return [path for path in (self.root / waiting_messages.FOLDER).rglob("*")
                if path.is_file() and path.name not in (".try", ".watch")]

    def turn(self, running):
        mark = self.data / ".turn-open"
        mark.touch() if running else mark.unlink(missing_ok=True)

    def send(self, text="the order", *, request_id=None, minutes=120, **options):
        self.request_id = request_id or str(uuid4())
        return application_waiting.send_when_free(
            self.route, body=MessageBody(text), request_id=self.request_id, kind="chat", minutes=minutes,
            now=lambda: self.time, sleep=self.sleep, **options).data

    def sleep(self, seconds):
        self.time += seconds
        self.each_second()

    def minute(self):
        """keepalive's every-minute job. Returns what it says it did."""
        self.keepalive_looks()
        return application_waiting.watch(self.route.selected, nullcontext, now=lambda: self.time, clock=lambda: self.time,
                                         sleep=self.sleep)

    def copies(self):
        return [json.loads(path.read_text())["body"] for path in waiting_messages.waiting(self.root, "example").get("worker", [])]

    def attempts(self, request_id=None):
        return [(one.observation.status, one.observation.reason) if one.observation else None
                for one in _receipt(self.route, request_id or self.request_id).message_attempts]


@pytest.fixture
def desk(estate, monkeypatch):  # noqa: F811
    route, package, _conn = estate
    return Desk(route, package, monkeypatch)


def test_a_free_bot_gets_the_message_at_once(desk):
    answer = desk.send()
    assert (answer["delivery"], answer["integrity_verdict"]) == ("received", "delivered")
    assert len(desk.typed) == 1 and desk.copies() == [] == desk.notices


def test_a_busy_bot_gets_it_when_its_turn_is_over_and_only_once(desk):
    desk.turn(True)
    first = desk.send()
    assert (first["delivery"], first["recording"], first["transport"], first["held_for"], first["waiting_before"]) == (
        "held", "committed", "not_attempted", "idle", 0)
    assert abs(waiting_messages.datetime.fromisoformat(first["held_until"]).timestamp() - desk.time - 120 * MINUTE) < 2
    again = desk.send(request_id=desk.request_id)
    assert {key: again[key] for key in first if key != "replayed"} == {key: first[key] for key in first if key != "replayed"}
    plain = application_messages.deliver_bound_message(
        desk.route, body=MessageBody("the order"), request_id=desk.request_id, retry_uncertain=True).data
    assert plain["delivery"] == "held" and desk.copies() == ["the order"]
    assert desk.minute() == [] == desk.typed == desk.attempts(), "a look is no attempt"
    desk.turn(False)
    assert desk.minute() == [f"{first['message_id']} to worker: in"]
    assert len(desk.typed) == 1 and desk.copies() == [] == desk.notices
    desk.turn(False)
    assert desk.minute() == [] and len(desk.typed) == 1
    last = desk.send(request_id=desk.request_id)
    assert (last["delivery"], last["recording"], len(desk.typed)) == ("received", "committed", 1)


def test_nothing_is_typed_while_anything_else_has_the_bot(desk, monkeypatch):
    """A menu, text in the box, a limit, a start, a compaction or a stop asked for: it waits, and nobody is told."""
    starting = desk.root / "state/pane-send/socket-worker--worker.starting"
    starting.parent.mkdir(parents=True, exist_ok=True)
    desk.turn(True)
    desk.send()
    desk.turn(False)
    for name in (".turn-open", ".limit", ".interrupted", ".compact-request", ".compact-sent"):
        (desk.data / name).touch()
        assert desk.minute() == [], name
        (desk.data / name).unlink()
    starting.write_text(str(os.getpid()))
    assert desk.minute() == []
    starting.unlink()
    with monkeypatch.context() as asked:
        asked.setattr(application_waiting.stop_request, "on_record", lambda root, bot_dir: "a stop")
        assert desk.minute() == []
    assert desk.looks == 0, "the screen is not read before the marks allow it"
    desk.at_rest = False
    assert desk.minute() == [] and 0 < desk.looks <= 13, "a screen that is no place for it is read every few seconds"
    assert desk.typed == desk.notices == desk.attempts() == []
    desk.at_rest = True
    assert len(desk.minute()) == 1 == len(desk.typed)


def test_one_look_that_finds_the_bot_free_is_not_enough(desk):
    desk.turn(True)
    desk.send()
    desk.turn(False)
    desk.each_second = lambda: setattr(desk, "at_rest", not desk.at_rest)
    assert desk.minute() == [] == desk.typed


def test_a_turn_ended_by_escape_keeps_nothing_waiting(desk):
    """It leaves its mark behind. keepalive has seen the empty box since."""
    desk.turn(True)
    desk.send()
    (desk.data / ".idle").touch()
    os.utime(desk.data / ".turn-open", (desk.time - MINUTE, desk.time - MINUTE))
    assert len(desk.minute()) == 1 == len(desk.typed)


def test_waiting_messages_go_in_oldest_first_and_one_for_each_free_moment(desk):
    desk.turn(True)
    for text in ("first", "second"):
        desk.send(text)
        desk.time += 1
    desk.turn(False)
    late = desk.send("third")
    assert (late["delivery"], late["waiting_before"]) == ("held", 2) and desk.typed == [], "it does not overtake"
    for left in (["second", "third"], ["third"], []):
        assert len(desk.minute()) == 1 and desk.copies() == left
        assert desk.minute() == [], "its own turn runs now"
        desk.turn(False)
    assert len(desk.typed) == 3


@pytest.mark.parametrize("how", ["time", "stop"])
def test_one_that_does_not_go_in_ends_once_and_its_sender_is_told_why(desk, how):
    """The screen is busy too, as in a real turn: the record names the end, not the screen."""
    desk.turn(True)
    desk.at_rest = False
    answer = desk.send(minutes=1)
    if how == "stop":
        stop_record.write_stop(desk.data.parent, by="bot:example/manager", reason=None, request_id=str(uuid4()))
        why = "worker was stopped"
    else:
        desk.time += MINUTE
        why = "its time was up"
    assert desk.minute() == [f"{answer['message_id']} to worker: ended"]
    assert desk.attempts() == [("failed", why)]
    (bot, text), = desk.notices
    assert bot == "caller" and text.startswith(f"Your message {answer['message_id']} to example/worker did not go in: {why}.")
    desk.turn(False)
    desk.at_rest = True
    assert desk.minute() == [] == desk.typed == desk.files() and len(desk.notices) == 1


@pytest.mark.parametrize("fault", ["route", "texts"])
def test_one_that_cannot_be_sent_stops_no_other_and_ends_at_its_time(desk, monkeypatch, capsys, fault):
    """The way to it is gone, or its team stopped keeping message texts: each attempt raises, and so does the record of
    the end."""
    desk.turn(True)
    first = {**desk.send("first", minutes=2), "request_id": desk.request_id}
    desk.time += 1
    desk.send("second")
    desk.turn(False)
    if fault == "route":
        ways = planned_restart.route_again

        def way(root, package, item, resolve=None):
            if item["message_id"] == first["message_id"]:
                raise ValueError("no way to it")
            return ways(root, package, item)

        monkeypatch.setattr(planned_restart, "route_again", way)
        assert len(desk.minute()) == 1 == len(desk.typed) and desk.copies() == ["first"], "the second did not wait for it"
        desk.turn(False)
    else:
        monkeypatch.setattr(message_operations, "_load_capture_config", lambda root: {"example": "metadata"})
        assert desk.minute() == [] == desk.typed and desk.copies() == ["first", "second"]
        assert capsys.readouterr().err.count("projection changed") == 2, "each is tried once in a minute"
    assert desk.notices == []
    desk.time += 2 * MINUTE
    assert desk.minute() == [f"{first['message_id']} to worker: ended"] and "first" not in desk.copies()
    (_bot, text), = desk.notices
    assert text == (f"Your message {first['message_id']} to example/worker did not go in: its time was up. Nothing was typed, "
                    "and it is not tried again.")
    with pytest.raises(CommandFailure) as again:
        desk.send("first", request_id=first["request_id"])
    assert "does not wait any more" in str(again.value) and "new request ID" in again.value.error.hint


def test_a_sender_that_takes_nothing_is_told_later_and_the_text_does_not_wait_for_it(desk):
    desk.turn(True)
    desk.send("the order", minutes=1)
    desk.time += MINUTE
    desk.sender_takes_it = False
    assert len(desk.minute()) == 1 and desk.notices == []
    owed, = desk.files()
    assert "the order" not in owed.read_text() and stat.S_IMODE(owed.stat().st_mode) == 0o600
    assert waiting_messages.message_ids(desk.root) == frozenset(), "for every reader the message has ended"
    began = desk.time
    assert desk.minute() == [] and desk.time - began <= 1, "one try a minute, and no look goes on for it"
    assert desk.told_as == [None, "notice 1"], "the second try is made under the first one's record"
    desk.sender_takes_it = True
    desk.minute()
    assert len(desk.notices) == 1 and desk.told_as[2:] == ["notice 1"] and desk.files() == []
    desk.minute()
    assert len(desk.notices) == 1


def test_a_notice_is_tried_for_a_day(desk):
    desk.turn(True)
    desk.send(minutes=1)
    desk.time += MINUTE
    desk.sender_takes_it = False
    desk.minute()
    desk.time += 24 * 60 * MINUTE - 5
    desk.minute()
    assert len(desk.told_as) == 2 and len(desk.files()) == 1
    desk.time += 10
    desk.minute()
    assert len(desk.told_as) == 2 and desk.files() == [] == desk.notices


def test_a_process_killed_between_an_end_and_its_copy_leaves_one_notice(desk, monkeypatch):
    desk.turn(True)
    desk.send(minutes=1)
    desk.time += MINUTE
    remove = Path.unlink

    def cut_off(path, **options):
        if path.suffix == ".json" and path.parent.name == "worker":
            raise KeyboardInterrupt
        remove(path, **options)

    with monkeypatch.context() as killed:
        killed.setattr(Path, "unlink", cut_off)
        with pytest.raises(KeyboardInterrupt):
            desk.minute()
    assert len(desk.files()) == 2 and desk.notices == []
    assert desk.minute() == [] == desk.files() and len(desk.notices) == 1 == len(desk.attempts())


@pytest.mark.parametrize("again", [True, False])
def test_a_command_killed_before_its_message_is_on_record_leaves_no_gap(desk, monkeypatch, again):
    """The copy comes first. The same command keeps the message anew; without it the sender is told."""
    desk.turn(True)
    with monkeypatch.context() as killed:
        killed.setattr(message_operations.RequestStore, "prepare", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            desk.send()
    assert desk.copies() == ["the order"] and _receipt(desk.route, desk.request_id) is None
    if again:
        assert desk.send(request_id=desk.request_id)["delivery"] == "held" and desk.copies() == ["the order"]
        desk.turn(False)
        assert len(desk.minute()) == 1 == len(desk.typed) and desk.files() == [] == desk.notices
        return
    desk.turn(False)
    said, = desk.minute()
    assert said.endswith("waits") and desk.notices == [], "its command may still be at it"
    desk.time += MINUTE
    said, = desk.minute()
    assert said.endswith("ended") and desk.files() == [] == desk.typed
    assert "its command ended before the message was on record" in desk.notices[0][1]


def test_one_sender_can_queue_the_same_request_id_in_two_fleets_for_one_bot(desk, estate, monkeypatch):  # noqa: F811
    """A qualified target and an explicit fleet can select different receipts for the same sender and recipient."""
    _, _, conn = estate
    route = desk.route
    now = "2026-09-28T00:00:00Z"
    uid = resolve(conn, "fleet", "other", now=now)
    origin = replace(route.origin, fleet=replace(route.origin.fleet, name="other"))
    caller = replace(route.caller, alias="bot:other/caller",
                     uid=resolve_party(conn, "bot:other/caller", now, uid))
    manager = replace(route.manager, alias="bot:other/manager",
                      uid=resolve_party(conn, "bot:other/manager", now, uid))
    local = replace(route, origin=origin, caller=caller, caller_fleet_uid=uid)
    foreign = replace(local, selected=origin, selected_fleet_uid=uid, manager=manager,
                      manager_destination=replace(route.manager_destination, fleet="other", socket="other-manager"))
    routes = {uid: foreign, local.selected_fleet_uid: local}
    monkeypatch.setattr(planned_restart, "route_again", lambda root, package, item: routes[item["fleet_uid"]])
    desk.turn(True)
    desk.route = foreign
    first = desk.send("first")
    desk.time += 1
    desk.route = local
    second = desk.send("second", request_id=desk.request_id)
    assert desk.copies() == ["first", "second"] and second["waiting_before"] == 1
    assert first["message_id"] != second["message_id"]
    desk.route = foreign
    assert desk.send("first", request_id=desk.request_id)["message_id"] == first["message_id"]
    desk.route = local
    for owner, answer in ((foreign, first), (local, second)):
        desk.turn(False)
        assert desk.minute() == [f"{answer['message_id']} to worker: in"]
        receipt = _receipt(owner, desk.request_id)
        assert receipt.intent.message_id == answer["message_id"] and len(receipt.message_attempts) == 1
    assert len(desk.typed) == 2 and desk.copies() == desk.notices == []


@pytest.mark.parametrize("damage", ["unreadable", "fleet_uid", "request_id", "message_id"])
def test_replacement_leaves_a_copy_whose_ownership_is_unclear(desk, monkeypatch, damage):
    desk.turn(True)
    with monkeypatch.context() as killed:
        killed.setattr(message_operations.RequestStore, "prepare", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            desk.send()
    copy, = desk.files()
    damaged = "{" if damage == "unreadable" else json.dumps({**waiting_messages.read(copy), damage: None})
    copy.write_text(damaged)
    desk.time += 1
    assert desk.send(request_id=desk.request_id)["delivery"] == "held"
    assert copy.read_text() == damaged and len(desk.files()) == 2


def test_a_command_killed_once_its_message_is_on_record_leaves_it_waiting(desk, monkeypatch):
    with monkeypatch.context() as killed:
        killed.setattr(message_operations, "_record", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            desk.send()
    assert _receipt(desk.route, desk.request_id) is not None and desk.attempts() == []
    assert desk.send(request_id=desk.request_id)["delivery"] == "held" and desk.copies() == ["the order"]
    assert len(desk.minute()) == 1 == len(desk.typed) and desk.files() == [] == desk.notices


def test_what_a_killed_process_wrote_halfway_goes(desk):
    desk.turn(True)
    desk.send()
    copy, = desk.files()
    half = copy.with_name(f".{copy.name}.abcd.tmp")
    half.write_text("the order")
    desk.minute()
    assert half.exists(), "it may be written right now"
    os.utime(half, (desk.time - MINUTE, desk.time - MINUTE))
    desk.minute()
    assert desk.files() == [copy]


def test_a_process_killed_before_it_typed_leaves_the_message_waiting(desk, monkeypatch):
    with monkeypatch.context() as killed:
        killed.setattr(application_waiting, "_free_twice", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            desk.send()
    assert desk.copies() == ["the order"] and desk.typed == []
    assert len(desk.minute()) == 1 == len(desk.typed)


@pytest.mark.parametrize("arrives", [True, False])
def test_after_an_attempt_that_may_have_typed_it_is_never_typed_again(desk, arrives):
    """The process was killed in the middle. The receipt says what came of it, else the sender gets the command for it."""
    desk.answers, desk.arrives = [KeyboardInterrupt()], arrives
    with pytest.raises(KeyboardInterrupt):
        desk.send()
    desk.typed.append("half of it")
    assert desk.copies() == ["the order"]
    said, = desk.minute()
    assert said.endswith("in" if arrives else "unclear") and desk.typed == ["half of it"] and desk.copies() == []
    assert ["may have been typed" in text and "Its receipt says whether it arrived: claudlobby " in text
            for _bot, text in desk.notices] == ([] if arrives else [True])
    assert desk.minute() == [] and desk.typed == ["half of it"]


@pytest.mark.parametrize("reason", [NOT_IDLE["busy"], NOT_IDLE["taken"], SESSION_ABSENT, message_transport.COMPACTING])
def test_an_attempt_that_typed_nothing_goes_on_waiting(desk, reason):
    """The turn began at the last moment, another sender had the screen, or an update took the bot down."""
    update = str(uuid4())
    _update(desk.root, update)
    desk.answers = [TransportOutcome("failed", reason=reason)]

    def goes_down():
        planned_restart.write_marker(desk.data.parent, request_id=update, reason="update")

    if reason == SESSION_ABSENT:
        look, calls = message_transport.at_rest, iter((None, goes_down))
        message_transport.at_rest = lambda *a: ((next(calls, None) or (lambda: None))(), look(*a))[1]
    try:
        answer = desk.send()
    finally:
        if reason == SESSION_ABSENT:
            message_transport.at_rest = look
    assert answer["delivery"] == "held" and desk.copies() == ["the order"] and desk.typed == []
    assert planned_restart.held(desk.root) == [], "the update keeps no second copy"
    planned_restart.clear_marker(desk.data.parent)
    assert len(desk.minute()) == 1 == len(desk.typed) and desk.notices == []


def test_a_bot_that_was_not_free_after_all_gets_one_attempt_a_minute(desk):
    """Two looks found it free and the send itself did not. Each attempt goes on record, so they must stay few."""
    desk.turn(True)
    desk.send()
    desk.turn(False)
    desk.answers = [TransportOutcome("failed", reason=NOT_IDLE["busy"])] * 99
    for minutes in (1, 2, 3):
        said, = desk.minute()
        assert said.endswith("waits") and desk.attempts() == [("failed", NOT_IDLE["busy"])] * minutes
    assert desk.copies() == ["the order"] and desk.typed == [] == desk.notices


def test_a_message_that_nothing_would_deliver_is_refused_and_leaves_no_trace(desk, monkeypatch):
    def refused():
        with pytest.raises(CommandFailure) as error:
            desk.send()
        assert "Nothing was recorded or sent" in str(error.value) and _receipt(desk.route, desk.request_id) is None
        return str(error.value)

    desk.time += 11 * MINUTE
    assert "keepalive does not look at worker" in refused()
    desk.keepalive_looks()
    with monkeypatch.context() as team:
        team.setattr(message_operations, "_load_capture_config", lambda root: {"example": "metadata"})
        assert "keeps no message texts" in refused()
    stop_record.write_stop(desk.data.parent, by="bot:example/manager", reason=None, request_id=str(uuid4()))
    assert "worker is stopped" in refused()
    assert desk.typed == desk.copies() == []


def test_only_this_user_can_read_a_copy(desk):
    desk.turn(True)
    desk.send()
    path = waiting_messages.find(desk.root, next(iter(waiting_messages.message_ids(desk.root))))
    assert path.parent == desk.root / "state/waiting-messages/example/worker"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert {stat.S_IMODE(folder.stat().st_mode) for folder in list(path.parents)[:3]} == {0o700}


def test_a_message_to_another_teams_bot_says_where_its_text_lies(desk):
    desk.turn(True)
    own = desk.send()
    assert "held_in" not in own and "lies on this computer" not in own["delivery_note"]
    peer = desk.route.peer_context
    route = replace(desk.route, peer_context=replace(peer, fleet=replace(peer.fleet, name="other")))
    answer = application_messages.waits_answer(route, own).data
    assert answer["held_in"] == "state/waiting-messages/other/worker" and answer["held_in"] in answer["delivery_note"]


@pytest.mark.parametrize("text", ["{", '{"until": 99999999999}'], ids=["cut off", "without its message"])
def test_a_copy_that_cannot_be_read_stops_no_other_and_its_sender_is_told(desk, capsys, text):
    desk.turn(True)
    lost = desk.send("lost")
    damaged, = desk.files()
    damaged.write_text(text)
    desk.time += 1
    desk.send()
    desk.turn(False)
    assert len(desk.minute()) == 1 == len(desk.typed) and desk.files() == []
    assert capsys.readouterr().err.count(str(damaged)) == 1
    (bot, text), = desk.notices
    assert bot == "caller" and text.startswith(f"Your message {lost['message_id']} to example/worker is not tried any more: "
                                               "its copy cannot be read")


@pytest.mark.parametrize("text", ["{", '{"until": 99999999999}'])
def test_a_file_that_is_no_copy_stays_and_stops_nothing(desk, text):
    desk.turn(True)
    desk.send()
    stray = desk.root / "state/waiting-messages/example/worker/0-stray.json"
    stray.write_text(text)
    desk.time += 1
    assert desk.send("the next")["waiting_before"] == 1, "nobody waits behind it"
    for typed in (1, 2):
        desk.turn(False)
        assert len(desk.minute()) == 1 and len(desk.typed) == typed
    desk.turn(False)
    assert desk.send("at once")["delivery"] == "received"
    began = desk.time
    assert desk.minute() == [] == desk.notices and desk.time == began and desk.files() == [stray]


def test_the_look_ends_when_nothing_waits(desk):
    desk.turn(True)
    desk.send(minutes=1)
    began = desk.time
    desk.minute()
    assert 50 <= desk.time - began <= 60, "just under a minute while something waits"
    desk.time, began = began + MINUTE, began + MINUTE
    assert len(desk.minute()) == 1 and desk.time - began <= 1
    began = desk.time
    assert desk.minute() == [] and desk.time == began


def test_the_owners_page_says_that_it_waits():
    channel = {"threads": [{"messages": [{"msg_id": "msg_a", "delivery": None, "delivery_state": None}]}]}
    message = _mark_held(channel, frozenset({"msg_a"}), WAITS_PHRASE)["threads"][0]["messages"][0]
    assert message["delivery_state"] == "Waiting — until it is free"


@pytest.mark.parametrize(("screen", "rest"), [
    ("idle-placeholder", True), ("compact-idle-before-turn", True), ("compact-running-turn", False),
    ("compact-question-menu", False), ("usage-limit-menu", False), ("input-typed-unsubmitted", False),
    ("compact-compacting", False), ("idle-resend-placeholder", True), ("idle-resend-placeholder newer", True),
    ("input-queued-hint", False), ("unknown-blank", False),
])
def test_a_recorded_screen_is_at_rest_only_with_no_turn_no_menu_and_an_empty_box(screen, rest):
    """Screens recorded from Claude Code, read by at_rest's real script. Only the capture is replaced. The box that asks
    for a message after a failed turn is empty, in its older and its newer words."""
    name, _, newer = screen.partition(" ")
    frame = (Path(__file__).parent / "fixtures/pane-states" / f"{name}.txt").read_text()
    if newer:
        assert "Resend your message to try again" in frame
        frame = frame.replace("Resend your message to try again", "Send a message to try again")

    def runner(command, *, env, **kwargs):
        script = command[4].replace('pane=$(pane_capture "$2" "=$3:" 2>/dev/null)', 'pane=$FRAME')
        assert script != command[4]
        return subprocess.run([*command[:4], script, *command[5:]], env={**env, "FRAME": frame}, capture_output=True)

    root = Path(__file__).parents[1]
    destination = message_transport.TransportDestination(root, "fleet", "socket", "worker", root)
    package = replace(source_package(), native=root / "claudlobby/_runtime_scripts")
    assert message_transport.at_rest(package, destination, runner=runner) is rest


def test_only_an_idle_only_send_calls_a_taken_screen_a_failed_one(estate):  # noqa: F811
    """Its helper never got the lock of the screen, so nothing was typed. A plain send answers as before."""
    route, package, _conn = estate
    seen = []

    def runner(command, *, input, env, timeout):
        seen.append(env.get("PANE_SEND_LOCK_WAIT_S"))
        return subprocess.CompletedProcess(command, 75, b"transport-v1\tinvoked\ntransport-v1\tresult\t75\t\t\n",
                                           b"pane_send: payload NOT sent to worker (socket s): another send\n")

    outcomes = [message_transport.send(package, route.peer_destination, message_id="msg_" + "a" * 32, body="text",
                                       runner=runner, lease=lambda *a: None, idle_only=only) for only in (True, False)]
    assert [(one.status, one.reason == NOT_IDLE["taken"]) for one in outcomes] == [("failed", True), ("unknown", False)]
    assert seen[1] is None and float(seen[0]) < 30


def test_a_notice_that_goes_on_being_tried_has_one_record(monkeypatch):
    """One message and one failed attempt for all that typed nothing, then the attempt that went in."""
    facts, sent = [], []
    outcomes = iter([TransportOutcome("failed", reason="held")] * 3 + [TransportOutcome("submitted", "sha256:" + "a" * 64, 9, 0)])
    context = SimpleNamespace(fleet=SimpleNamespace(name="example"), paths=SimpleNamespace(root=Path("/"), package=None))
    monkeypatch.setattr(message_context, "_transport", lambda _context, bot: SimpleNamespace(session=bot))
    monkeypatch.setattr(message_transport, "send",
                        lambda _p, _d, *, message_id, body, repeatable: sent.append((message_id, repeatable)) or next(outcomes))
    monkeypatch.setattr("claudlobby.plane.emit_api.emit_batch", lambda root, batch, **options: facts.extend(batch))
    known = None
    for status in ("failed", "failed", "failed", "submitted"):
        came = system_notice.attempt(context, "caller", "text", source="waiting-messages", again=known, repeatable=True)
        assert came.status == status and came.message_id == (known or came.message_id)
        known = came.message_id
    assert set(sent) == {(known, True)} and {fact["payload"]["msg_id"] for fact in facts} == {known}
    assert [(fact["event_type"], fact["payload"].get("attempt_no"), fact["payload"].get("state")) for fact in facts] == [
        ("communication", None, None), ("transmission", 1, "failed"), ("transmission", 2, "pane_submitted")]


def test_the_minute_job_starts_the_look_only_while_something_waits_for_its_team(tmp_path):
    real, native = Path(__file__).parents[1] / "claudlobby/_runtime_scripts", tmp_path / "native"
    native.mkdir()
    (tmp_path / "local/example/runtime/bots").mkdir(parents=True)
    calls = tmp_path / "calls"
    (native / "keepalive-all.sh").write_bytes((real / "keepalive-all.sh").read_bytes())
    (native / "keepalive.sh").write_text("#!/bin/bash\nexit 0\n")
    (native / "keepalive.sh").chmod(0o755)
    (native / "lib-common.sh").write_text(
        f'. "{real}/lib-common.sh"\nclaudlobby_cli() {{ printf "%s\\n" "$*" >> "$CALLS"; }}\n')

    def sweep():
        calls.write_text("")
        ended, held = os.pipe()  # the one that runs beside the sweep has it too, so its end is waited for as well
        done = subprocess.run(["/bin/bash", str(native / "keepalive-all.sh"), "example"], timeout=30, text=True,
                              env=constructed_env(CLAUDLOBBY_ROOT=tmp_path, HOME=tmp_path, CALLS=calls),
                              capture_output=True, pass_fds=(held,))
        os.close(held)
        assert os.read(ended, 1) == b"" and done.returncode == 0, done.stderr
        os.close(ended)
        return [line for line in calls.read_text().splitlines() if "_waiting-messages-tick" in line]

    copies = tmp_path / "state/waiting-messages"
    (copies / "example/worker").mkdir(parents=True)
    (copies / "other/worker").mkdir(parents=True)
    (copies / "other/worker/1.json").touch()
    assert sweep() == []
    for name in ("1.json", "2.json"):
        (copies / "example/worker" / name).touch()
    assert sweep() == [f"--root {tmp_path} _waiting-messages-tick example"]
    for left in ("1.json", "2.json"):
        (copies / "example/worker" / left).unlink()
    (copies / "example/worker/.try").touch()
    assert sweep() == [], "a lock is nothing that waits"
    for name in ("1.notice", ".1.json.abcd.tmp"):
        (copies / "example/worker" / name).touch()
        assert sweep() == [f"--root {tmp_path} _waiting-messages-tick example"]
        (copies / "example/worker" / name).unlink()
