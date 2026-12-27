"""#4075: `bot leave-alone`, and what every command that restarts or stops a bot does while a note stands.

The note itself is in tests/test_leave_alone.py. Here the worker CLI runs over its fake computer
(tests/test_bot_operations.py): no bot is started or stopped, and nothing reaches the plane.
"""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, leave_alone, planned_restart, stop_record
from claudlobby.__main__ import main
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_stop import worker  # noqa: F401

HOUR = 3600
WHEN = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
WAY_ON = "to do it anyway, take the note away first: bot leave-alone worker --end"


@pytest.fixture(autouse=True)
def session(monkeypatch):
    """Whether the bot has a session, as the status page's own look tells it; no tmux is asked."""
    seen = SimpleNamespace(alive=True, unanswered=False)

    def look(_fleet, _paths, bots=None, unanswered=None, pids=None):
        if seen.unanswered:
            unanswered.update(bots)
        return set(bots) if seen.alive else set()
    monkeypatch.setattr("claudlobby.status._check_tmux_sessions", look)
    return seen


@pytest.fixture
def lead(worker):  # noqa: F811
    from claudlobby import bot_stop

    return bot_stop._scope(worker.root, "example", "worker").manager


def _act_as(monkeypatch, worker, bot):  # noqa: F811
    """From here on the commands come from this bot's own session."""
    for name, value in {"FLEET_NAME": "example", "BOT_ID": bot, "FLEET_ROOT": worker.root,
                        "BOT_DIR": worker.root / "runtime/bots" / bot, "CLAUDLOBBY_ROOT": worker.root,
                        "CLAUDLOBBY_INSTALLATION": worker.installation.directory}.items():
        monkeypatch.setenv(name, str(value))


def _note(worker):  # noqa: F811
    return leave_alone.standing(worker.dir)


def _say(worker, capsys, *argv):  # noqa: F811
    assert main(["--root", str(worker.root), "bot", "leave-alone", "worker", *argv]) == 0
    return capsys.readouterr().out.splitlines()


def _unreadable(worker):  # noqa: F811
    (worker.dir / "data/.leave-alone").write_text("{}\n")


# The command


def test_a_person_sets_a_note_changes_it_and_takes_it_away(worker, capsys):  # noqa: F811
    before = int(time.time())
    said = _say(worker, capsys, "--reason", "looking into a hang")
    note = _note(worker)
    assert (note.by, note.reason) == ("operator", "looking into a hang")
    assert 4 * HOUR <= note.until - before < 4 * HOUR + 60
    assert said == [
        f"example/worker: left alone until {note.end} (set by operator): looking into a hang",
        "Nothing restarts or stops it before then, but for a host update or a restart of the computer. "
        "To take the note away, run bot leave-alone worker --end."]
    data = worker.call("bot", "leave-alone", "worker", "--reason", "still at it", "--for", "3d")["data"]
    note = _note(worker)
    assert 72 * HOUR <= note.until - before < 72 * HOUR + 60
    assert {name: data[name] for name in ("fleet", "bot", "state", "by", "reason", "set_at", "until", "recording")} == {
        "fleet": "example", "bot": "worker", "state": "set", "by": "operator", "reason": "still at it",
        "set_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(note.set_at)), "until": note.end,
        "recording": "committed"}
    ended = _say(worker, capsys, "--end")
    assert ended == ["example/worker: no longer left alone. "
                     f"The note was set {data['set_at']} by operator: still at it"]
    assert _note(worker) is None and not (worker.dir / "data/.leave-alone").exists()
    assert _say(worker, capsys, "--end") == ["example/worker: not left alone. Nothing changed."]
    assert worker.native.actions == []


def test_each_change_leaves_one_event_and_no_change_leaves_none(worker):  # noqa: F811
    worker.call("bot", "leave-alone", "worker", "--end")
    assert worker.rows == []
    worker.call("bot", "leave-alone", "worker", "--reason", "a look", "--for", "30m")
    note = _note(worker)
    worker.call("bot", "leave-alone", "worker", "--end")
    left, ended = worker.rows
    for row in (left, ended):
        assert (row["payload"]["subject_kind"], row["payload"]["subject"], row["payload"]["source"]) == (
            "actor", "bot:example/worker", "lifecycle")
        assert row["payload"]["data"].pop("request_id")
    assert (left["payload"]["event"], left["payload"]["data"]) == (
        "bot_left_alone", {"by": "operator", "reason": "a look", "until": note.end})
    assert (ended["payload"]["event"], ended["payload"]["data"]) == (
        "bot_leave_alone_ended", {"by": "operator", "set_by": "operator", "reason": "a look"})


def test_an_unreadable_note_is_taken_away_and_said_to_be(worker, capsys):  # noqa: F811
    _unreadable(worker)
    assert _say(worker, capsys, "--end") == [
        "example/worker: no longer left alone. The note could not be read; it is removed."]
    assert _note(worker) is None
    assert worker.rows[0]["payload"]["data"].items() >= {"by": "operator", "set_by": None, "reason": None}.items()
    _unreadable(worker)
    data = worker.call("bot", "leave-alone", "worker", "--end")["data"]
    assert (data["state"], data["by"], data["reason"], data["set_at"]) == ("ended", None, None, None)
    assert re.fullmatch(WHEN, data["until"])
    data = worker.call("bot", "leave-alone", "worker", "--end")["data"]
    assert (data["state"], data["by"], data["reason"], data["set_at"], data["until"]) == ("none", *[None] * 4)


def test_a_bot_without_a_session_can_be_left_alone_and_it_is_said(worker, session, capsys):  # noqa: F811
    session.alive = False
    gone = "Its session is gone, and keepalive does not bring it back before then."
    assert _say(worker, capsys, "--reason", "kept as it is")[2:3] == [gone]
    session.unanswered = True  # a look without an answer says nothing about the session
    assert gone not in _say(worker, capsys, "--reason", "kept as it is")


@pytest.mark.parametrize("status, recording, line", [
    ("spooled", "queued", "The shared record is not available now; the event waits and is recorded later."),
    ("refused", "degraded", "The shared record did not take the event."),
    (None, "degraded", "The shared record did not take the event.")])
def test_a_note_stands_without_the_shared_record_and_the_answer_says_so(  # noqa: F811
        worker, monkeypatch, capsys, status, recording, line):
    def emit(_root, events, **_how):
        if status is None:
            raise OSError("the plane is unavailable")
        return [SimpleNamespace(status=status) for _ in events]
    monkeypatch.setattr("claudlobby.plane.emit_api.emit_batch", emit)
    assert _say(worker, capsys, "--reason", "a look")[-1] == line and _note(worker) is not None
    assert worker.call("bot", "leave-alone", "worker", "--end")["data"]["recording"] == recording


def test_a_bot_that_is_down_or_to_go_down_has_nothing_to_leave_alone(worker, session, monkeypatch):  # noqa: F811
    def refused():
        answer = worker.call("bot", "leave-alone", "worker", "--reason", "a look", expected=4)
        assert _note(worker) is None and worker.rows == []
        return answer["error"]["message"]
    worker.ask()
    waits = "a stop is on record for worker, so it can't be left alone; bot stop worker --cancel takes the stop back"
    assert refused() == waits
    request = worker.root / "state/stop-requests/com.example.worker.json"
    request.write_text("{}\n")
    assert refused() == waits
    request.unlink()
    with monkeypatch.context() as update:
        update.setattr(planned_restart, "active", lambda *_args, **_how: {"by": "update"})
        assert refused() == planned_restart.describe("worker")
    stop_record.write_stop(worker.dir, by="operator", reason=None, request_id="earlier")
    session.alive = False
    assert refused() == ("worker is stopped, so there is no session to leave alone; "
                         "bot start worker brings it back")
    session.alive = True  # brought back by hand: the record was left behind
    worker.call("bot", "leave-alone", "worker", "--reason", "a look")


def test_a_note_does_not_slip_in_behind_a_command_at_work_on_the_same_bot(worker):  # noqa: F811
    how = ("bot", "leave-alone", "worker", "--reason", "a look")
    with bot_operations._operation_lock(worker.root, "bot restart", "example", "worker"):
        refused = worker.call(*how, expected=4)["error"]
    assert "bot restart of example/worker" in refused["message"] and refused["retryable"] is True
    assert _note(worker) is None
    # One at work on another bot, a sweep say, looks for the note when it turns to this one.
    with bot_operations._operation_lock(worker.root, "bot restart", "example", "other"):
        worker.call(*how)
    assert _note(worker) is not None
    # A command that was killed leaves its name there, but not the lock.
    (worker.root / "state/bot-lifecycle.lock").write_text("bot restart of example/worker, since then, process 1")
    worker.call(*how)


@pytest.mark.parametrize("argv, said", [
    ([], "--reason is needed to set a note; --end takes one away"),
    (["--for", "4h"], "--reason is needed to set a note; --end takes one away"),
    (["--end", "--reason", "x"], "--reason is needed to set a note; --end takes one away"),
    (["--end", "--for", "4h"], "--reason is needed to set a note; --end takes one away"),
    (["--reason", "x", "--for", "73h"], "--for takes a time from 1m to 72h, such as 30m, 4h or 3d"),
    (["--reason", "two\nlines"], "--reason must be one line of 1 to 200 characters that can be seen")])
def test_what_was_asked_wrongly_is_named_and_nothing_is_set(worker, argv, said):  # noqa: F811
    refused = worker.call("bot", "leave-alone", "worker", *argv, expected=2)["error"]
    assert (refused["code"], refused["message"]) == ("invalid_argument", said) and _note(worker) is None


def test_a_manager_may_leave_a_bot_of_its_team_alone_but_a_persons_word_stands(  # noqa: F811
        worker, lead, monkeypatch):
    worker.call("bot", "leave-alone", "worker", "--reason", "a person's")
    with monkeypatch.context() as as_lead:
        _act_as(as_lead, worker, lead)
        for argv in (["--end"], ["--reason", "mine"]):
            refused = worker.call("bot", "leave-alone", "worker", *argv, expected=4, use_root=False)
            assert refused["error"]["message"] == "a person set this note, so a bot can't change it or take it away"
        assert _note(worker).reason == "a person's"
    _unreadable(worker)
    with monkeypatch.context() as as_lead:
        _act_as(as_lead, worker, lead)
        refused = worker.call("bot", "leave-alone", "worker", "--end", expected=4, use_root=False)["error"]
        assert refused["message"] == ("the note can't be read, and it may be a person's, so a bot can't change it "
                                      "or take it away")
    worker.call("bot", "leave-alone", "worker", "--end")
    with monkeypatch.context() as as_lead:
        _act_as(as_lead, worker, lead)
        data = worker.call("bot", "leave-alone", "worker", "--reason", "mine", use_root=False)["data"]
        assert data["by"] == f"bot:example/{lead}"
        assert worker.call("bot", "leave-alone", "worker", "--end", use_root=False)["data"]["state"] == "ended"


def test_a_worker_leaves_nobody_alone_and_a_manager_not_itself(worker, lead, monkeypatch):  # noqa: F811
    for asks, bot in (("worker", "worker"), ("worker", lead), (lead, lead)):
        with monkeypatch.context() as as_bot:
            _act_as(as_bot, worker, asks)
            refused = worker.call("bot", "leave-alone", bot, "--reason", "x", expected=4, use_root=False)
            assert refused["error"]["message"] == "only the selected fleet manager may operate another bot"
    assert _note(worker) is None
