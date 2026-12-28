"""#4075: `bot leave-alone`, and what every command that restarts or stops a bot does while a note stands.

The note itself is in tests/test_leave_alone.py. Here the worker CLI runs over its fake computer
(tests/test_bot_operations.py): no bot is started or stopped, and nothing reaches the plane.
"""
from __future__ import annotations

import ast
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

from claudlobby import bot_operations, bot_stop, leave_alone, planned_restart, stop_record, stop_request
from claudlobby.__main__ import main
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_stop import worker  # noqa: F401
from tests.test_fleet_stop import team  # noqa: F401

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


def _event(row):
    """Its type and what it says, without the ID that every such row has."""
    said = dict(row["payload"]["data"]["data"])
    assert said.pop("request_id")
    return row["payload"]["event"], said


# The command


def test_a_person_sets_a_note_changes_it_and_takes_it_away(worker, capsys):  # noqa: F811
    before = int(time.time())
    said = _say(worker, capsys, "--reason", "looking into a hang")
    note = _note(worker)
    assert (note.by, note.reason) == ("operator", "looking into a hang")
    assert 4 * HOUR <= note.until - before < 4 * HOUR + 60
    assert said == [
        f"example/worker: left alone until {note.end} (set by operator): looking into a hang",
        "Nothing restarts or stops it before then, but for a host update, a restart of the computer or a stop of the "
        "whole team on the website. "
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
        assert (row["emitter"], row["payload"]["subject_kind"], row["payload"]["subject"]) == (
            "lifecycle", "actor", "bot:example/worker")
    assert _event(left) == ("bot_left_alone", {"by": "operator", "reason": "a look", "until": note.end})
    assert _event(ended) == ("bot_leave_alone_ended", {"by": "operator", "set_by": "operator", "reason": "a look"})


def test_an_unreadable_note_is_taken_away_and_said_to_be(worker, capsys):  # noqa: F811
    _unreadable(worker)
    assert _say(worker, capsys, "--end") == [
        "example/worker: no longer left alone. The note could not be read; it is removed."]
    assert _note(worker) is None
    assert _event(worker.rows[0]) == ("bot_leave_alone_ended", {"by": "operator", "set_by": None, "reason": None})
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


# What refuses while the note stands


def _set(bot_dir, **how):
    return leave_alone.leave(bot_dir, **{"by": "operator", "reason": "a look", "seconds": 4 * HOUR, **how})


def _in_json(note):
    return {"until": note.end, "by": note.by, "reason": note.reason}


@pytest.mark.parametrize("argv, done", [
    (["restart"], "restarted"), (["restart", "--fresh"], "restarted"), (["start"], "started"), (["stop"], "stopped"),
    (["stop", "--now"], "stopped"), (["compact"], "compacted")], ids=" ".join)
def test_a_command_refuses_while_the_note_stands_and_works_once_it_is_gone(worker, argv, done):  # noqa: F811
    note = _set(worker.dir)
    refused = worker.call("bot", argv[0], "worker", *argv[1:], expected=4)
    assert refused["error"]["message"] == (
        f"worker is left alone until {note.end} (set by operator: a look), so it was not {done}")
    assert refused["error"]["hint"] == WAY_ON and refused["error"]["retryable"] is False
    assert refused["data"]["left_alone"] == _in_json(note)
    assert worker.native.actions == [] and "svc_bot_control_exact" not in worker.native.calls
    assert worker.request() is None and not (worker.dir / "data/.stopped").exists() and worker.rows == []
    worker.call("bot", "leave-alone", "worker", "--end")
    worker.call("bot", argv[0], "worker", *argv[1:])


def test_a_note_that_cannot_be_read_refuses_in_its_own_words(worker):  # noqa: F811
    _unreadable(worker)
    refused = worker.call("bot", "restart", "worker", expected=4)
    until = _note(worker).end
    assert refused["error"]["message"] == ("a note to leave worker alone is on record but can't be read; "
                                           f"it counts until {until}, so it was not restarted")
    assert refused["error"]["hint"] == WAY_ON
    assert refused["data"]["left_alone"] == {"until": until, "by": None, "reason": None}


def test_a_bot_is_told_who_can_take_the_note_away(worker, lead, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bot_operations, "_schedule_self_restart", lambda **_how: pytest.fail("restarted itself"))
    person, manager = "operator", f"bot:example/{lead}"
    for by, asks, hint in ((person, lead, "only a person can take this note away"),
                           (person, "worker", "only a person can take this note away"),
                           (manager, "worker", "your team's manager or a person can take this note away"),
                           (manager, lead, WAY_ON)):
        leave_alone.end(worker.dir, by=person)
        _set(worker.dir, by=by)
        with monkeypatch.context() as as_bot:
            _act_as(as_bot, worker, asks)
            refused = worker.call("bot", "restart", "worker", expected=4, use_root=False)["error"]
        assert refused["message"].endswith("so it was not restarted") and refused["hint"] == hint


def test_what_neither_restarts_nor_stops_goes_on(worker):  # noqa: F811
    _set(worker.dir)
    worker.call("bot", "interrupt", "worker")
    worker.call("bot", "handoff", "worker")
    assert _note(worker) is not None


def test_a_bot_is_refused_its_own_compaction_and_can_still_take_a_request_back(worker, monkeypatch):  # noqa: F811
    _act_as(monkeypatch, worker, "worker")
    asked = worker.dir / "data/.compact-request"

    def compact(*more, **how):
        return worker.call("bot", "compact", "worker", "--request-id", str(uuid.uuid4()), *more, use_root=False, **how)
    note = _set(worker.dir)
    refused = compact("--carry-on", expected=4)
    assert refused["error"]["message"].endswith("so it was not compacted")
    assert refused["data"]["left_alone"] == _in_json(note) and not asked.exists()
    leave_alone.end(worker.dir, by="operator")
    assert compact()["data"]["outcome"] == "requested" and asked.exists()
    _set(worker.dir)
    assert compact("--cancel")["data"]["outcome"] == "cancelled" and not asked.exists()


@pytest.mark.parametrize("running", [True, False], ids=["restart", "start"])
def test_a_note_set_while_the_bot_is_brought_back_is_heeded_before_the_effect(  # noqa: F811
        worker, monkeypatch, running):
    if not running:
        worker.call("bot", "stop", "worker", "--now")
    worker.native.actions.clear()
    call = worker.native.call

    def noted(function, *args, **kwargs):
        if function == "svc_activation_bot_fence":
            _set(worker.dir)
        return call(function, *args, **kwargs)
    monkeypatch.setattr(worker.native, "call", noted)
    refused = worker.call("bot", "restart" if running else "start", "worker", expected=4)
    assert "worker is left alone until" in refused["error"]["message"] and worker.native.actions == []


def test_a_fresh_start_that_has_stopped_the_job_brings_the_bot_back_all_the_same(worker, monkeypatch):  # noqa: F811
    worker.native.session = "absent"
    call = worker.native.call

    def noted(function, *args, **kwargs):
        if function == "svc_bot_disenroll_exact":
            _set(worker.dir)
        return call(function, *args, **kwargs)
    monkeypatch.setattr(worker.native, "call", noted)
    worker.call("bot", "start", "worker", "--fresh")
    assert worker.native.actions == ["stop", "start"]


def test_a_stop_on_record_is_carried_out_past_a_note(worker):  # noqa: F811
    """Neither can be asked for while the other stands, so this is a stop that came first by a moment."""
    worker.ask()
    _set(worker.dir)
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopped"


# What the views say


def _views(note, **how):
    from claudlobby.status import BotStatus, format_bot_detail, format_json, format_table

    row = BotStatus(name="alex", left_alone=note, **how)
    return format_table([row], "acme"), format_bot_detail(row), json.loads(
        format_json([row], "acme"))["bots"][0]["left_alone"]


def test_the_status_page_names_the_note():
    note = leave_alone.Note(until=1767225600, by="bot:acme/ari", reason="a look", set_at=1767211200)
    table, detail, said = _views(note, tmux_alive=True)
    assert "  alex: left alone until 2026-01-01T00:00:00Z (set by bot:acme/ari): a look\n" in table
    assert ("  Left alone: until 2026-01-01T00:00:00Z (set 2025-12-31T20:00:00Z by bot:acme/ari): a look\n"
            "              To take the note away, run bot leave-alone alex --end.\n") in detail
    assert said == {"state": "set", "until": "2026-01-01T00:00:00Z", "by": "bot:acme/ari", "reason": "a look",
                    "set_at": "2025-12-31T20:00:00Z"}
    gone = "a look. Its session is gone, and keepalive does not bring it back before then."
    assert gone in _views(note)[0] and gone not in _views(note, session_undetermined=True)[0]
    unread = ("a note to leave it alone is on record but can't be read; it counts until 2026-01-01T00:00:00Z. "
              "To take it away, run bot leave-alone alex --end.")
    table, detail, said = _views(leave_alone.Note(until=1767225600))
    assert f"  alex: {unread}\n" in table and f"  Left alone: {unread}\n" in detail
    assert said == {"state": "unreadable", "until": "2026-01-01T00:00:00Z", "by": None, "reason": None, "set_at": None}
    table, detail, said = _views(None)
    assert said is None and "alone" not in table + detail


# A whole team

whole_team = pytest.mark.parametrize("cold", [{"worker-b": "testing"}], indirect=True, ids=["team"])
AT_ONCE = pytest.mark.parametrize("now", [False, True], ids=["after its step", "now"])


def _rows(answer):
    return {row["bot"]: row for row in answer["data"]["completed"]}


def _left_out(bot, note, done):
    return f"example/{bot}: left alone until {note.end} (set by operator: a look), so it was not {done}"


@whole_team
@AT_ONCE
def test_a_fleet_stop_leaves_the_bot_out_and_the_lead_runs_on_with_it(team, capsys, now):  # noqa: F811
    note, how = _set(team.dir("worker")), ("--now",) * now
    rows = _rows(team.call("fleet", "stop", *how))
    assert {bot: row["state"] for bot, row in rows.items()} == {
        "worker": "skipped", "worker-b": "stopped", "manager": "running"}
    assert (rows["worker"]["reason"], rows["worker"]["left_alone"]) == ("left_alone", _in_json(note))
    assert rows["worker-b"]["left_alone"] is None
    assert team.down() == ["worker-b"] and team.waits() == {}
    assert main(["--root", str(team.root), "fleet", "stop", *how]) == 0
    said = capsys.readouterr().out.splitlines()
    assert said[0] == _left_out("worker", note, "stopped") and said[-1] == (
        "To do it anyway, take the note away first: bot leave-alone BOT --end")
    assert "example/worker: manager was to stop after its team; it keeps running too, because worker does." in said


@whole_team
@AT_ONCE
def test_a_lead_that_is_stopped_already_is_not_said_to_run_on(team, capsys, now):  # noqa: F811
    _set(team.dir("worker"))
    team.call("bot", "stop", "manager", "--now")
    assert team.down() == ["manager"]
    assert main(["--root", str(team.root), "fleet", "stop", *("--now",) * now]) == 0
    said = capsys.readouterr().out
    assert "example/worker: left alone until " in said and "keeps running too" not in said
    assert team.down() == ["worker-b", "manager"]


@whole_team
@pytest.mark.parametrize("late", ["worker-b", "manager"])
def test_a_note_set_while_the_team_stops_at_once_counts_like_an_early_one(team, monkeypatch, late):  # noqa: F811
    stop, notes = bot_stop.stop_bot, {}

    def stop_bot(**how):
        if how["bot"] == "worker":
            notes[late] = _set(team.dir(late))
        return stop(**how)
    monkeypatch.setattr(bot_stop, "stop_bot", stop_bot)
    rows = _rows(team.call("fleet", "stop", "--now"))
    assert (rows[late]["state"], rows[late]["reason"]) == ("skipped", "left_alone")
    assert rows[late]["left_alone"] == _in_json(notes[late])
    if late == "manager":
        assert rows["worker-b"]["state"] == "stopped" and rows[late]["lead_kept"] is None
    else:
        assert rows["manager"]["state"] == "running" and rows[late]["lead_kept"] == "manager"
    assert team.down() == [bot for bot in ("worker", "worker-b") if bot != late]


@whole_team
@AT_ONCE
def test_a_lead_that_is_left_alone_runs_on_by_itself(team, capsys, now):  # noqa: F811
    note = _set(team.dir("manager"))
    assert main(["--root", str(team.root), "fleet", "stop", *("--now",) * now]) == 0
    said = capsys.readouterr().out
    assert _left_out("manager", note, "stopped") in said and "keeps running too" not in said
    assert team.down() == ["worker", "worker-b"] and team.waits() == {}


@whole_team
def test_the_leads_stop_of_its_workers_says_nothing_of_the_lead(team, capsys):  # noqa: F811
    _set(team.dir("worker"))
    assert main(["--root", str(team.root), "fleet", "stop", "--workers"]) == 0
    assert "keeps running too" not in capsys.readouterr().out and team.down() == ["worker-b"]


@whole_team
@pytest.mark.parametrize("action, done", [("restart", "restarted"), ("start", "started")])
def test_a_sweep_leaves_the_bot_out_and_goes_on(team, monkeypatch, capsys, action, done):  # noqa: F811
    from claudlobby import fleet_operations

    note, real, went = _set(team.dir("worker")), team.real, []

    def each(*, bot, **how):
        if bot == "worker":
            return real(bot=bot, **how)
        went.append(bot)
        return bot_operations.BotLifecycleResult("example", bot, None, "", "running", True, "bridge_ready")
    monkeypatch.setattr(fleet_operations, "set_bot_running", each)
    row = _rows(team.call("fleet", action))["worker"]
    assert (row["state"], row["reason"], row["left_alone"]) == ("skipped", "left_alone", _in_json(note))
    assert went == ["worker-b", "manager"]
    assert main(["--root", str(team.root), "fleet", action]) == 0
    said = capsys.readouterr().out.splitlines()
    assert said[0] == _left_out("worker", note, done)
    assert said.count("To do it anyway, take the note away first: bot leave-alone BOT --end") == 1


# The website


def _website_stops(team, now):  # noqa: F811
    from claudlobby.plane.team_running import STOP, TeamRun

    run = TeamRun(SimpleNamespace(root=team.root), None, "example", STOP, None, None)
    return {row["bot"]: row["state"] for row in run.stop(now)["bots"]}


@whole_team
@AT_ONCE
@pytest.mark.parametrize("made", ["a note", "one that can't be read", "one that can't be removed"])
def test_the_websites_stop_goes_past_the_note_and_takes_it_away(team, monkeypatch, now, made):  # noqa: F811
    rows = []
    monkeypatch.setattr("claudlobby.plane.emit_api.emit_batch", lambda _root, events, **_how: rows.extend(events) or [
        SimpleNamespace(status="committed")])
    path = team.dir("worker") / "data/.leave-alone"
    if made == "a note":
        _set(team.dir("worker"), by="bot:example/manager")
    elif made == "one that can't be read":
        path.write_text("{}\n")
    else:
        (path / "kept").mkdir(parents=True)
    assert _website_stops(team, now) == {"worker": "stopped", "worker-b": "stopped", "manager": "stopped"}
    assert team.down() == ["worker", "worker-b", "manager"]
    if made == "one that can't be removed":
        assert rows == []
        return
    assert leave_alone.standing(team.dir("worker")) is None and not path.exists()
    (row,) = rows
    by = "bot:example/manager" if made == "a note" else None
    assert row["payload"]["subject"] == "bot:example/worker"
    assert _event(row) == ("bot_leave_alone_ended", {  # by the owner, as every record names them
        "by": "operator", "set_by": by, "reason": "a look" if by else None})


@whole_team
@AT_ONCE
def test_the_websites_stop_takes_away_a_note_set_while_it_is_written_down(team, monkeypatch, now):  # noqa: F811
    """From when every stop is on record no note can be set, so ending them after that leaves none."""
    ask, notes = stop_request.ask, []

    def late(root, label, **how):
        if how["bot"] == "worker-b" and not notes:
            notes.append(_set(team.dir("worker-b")))
        return ask(root, label, **how)
    monkeypatch.setattr(stop_request, "ask", late)
    assert _website_stops(team, now) == {"worker": "stopped", "worker-b": "stopped", "manager": "stopped"}
    assert notes and leave_alone.standing(team.dir("worker-b")) is None


@whole_team
def test_a_website_stop_that_cannot_be_recorded_leaves_the_note(team, monkeypatch):  # noqa: F811
    from claudlobby import stop_request
    from claudlobby.plane.owner_access import AccessDenied

    _set(team.dir("worker"))
    ask = stop_request.ask

    def full(root, label, **how):
        if how["bot"] == "worker-b":
            raise OSError(28, "No space left on device")
        return ask(root, label, **how)
    monkeypatch.setattr(stop_request, "ask", full)
    with pytest.raises(AccessDenied):
        _website_stops(team, False)
    assert leave_alone.standing(team.dir("worker")) is not None and team.down() == []


# Every place that stops or starts a bot

PACKAGE = Path(leave_alone.__file__).parent
ACTS = re.compile(r"systemctl --user (?:re)?(?:start|stop|enable|disable|kill)\b|"
                  r"launchctl (?:bootstrap|bootout|kickstart)\b|\bkill-(?:session|server)\b")
# Count bound methods passed to an effect helper as well as direct calls.
ADAPTER_ACTIONS = {
    "activation_pause", "activation_start", "activation_resume", "activation_retire",
    "bot_enroll", "bot_disenroll", "stop_private_server", "stop_job",
    "run_host_job", "run_update_job", "enroll_update_job", "set_restart_notice",
}
ASKS = {  # the place, and what it calls before it acts
    "bot_operations.py: set_bot_running": "heed_note",
    "bot_stop.py: stop_bot": "heed_note",
    "_runtime_scripts/keepalive.sh: restart_bot_service": "_left_alone",
}
DOES_NOT_ASK = {  # why, and the places
    "the adapter forwards the caller's request": [
        f"standalone/supervision_inventory.py: {name}" for name in ADAPTER_ACTIONS],
    "stop_fleet leaves the bots with a note out first; the website's stop goes past the note and takes it away": [
        "fleet_stop.py: _record"],
    "an update restarts every bot that it changes": [f"update_services.py: {name}" for name in (
        "_activate", "_start_past_first_use", "quiesce_consumer", "unload_again", "_started_since", "_turn_off",
        "restore_consumer", "_restore_added")],
    "the canary's own bots": [f"canary.py: {name}" for name in ("_start", "_stop_recorder", "_stop_worker_server")],
    "a timed job, no bot": [
        "host_job_operations.py: _request_job", "job_operations.py: _stop_pinned", "git_update.py: _run_dispatched",
        "git_update.py: _continue_notice",
        *(f"standalone/update_job.py: {name}" for name in ("prepare_update_job", "set_restart_notice", "run_update_job"))],
    "it names a stop or a start and does neither": ["_runtime_scripts/fleet-memory-check.sh: (top)"],
    "a script that a person runs": ["_runtime_scripts/spin-up-bot.sh: _spin_up_bot",
                                    "_runtime_scripts/spin-down-bot.sh: (top)"],
    "a part of the start itself": [f"_runtime_scripts/{name}: (top)" for name in (
        "start-bot.sh", "install-bot.sh", "install-bot-systemd.sh")],
    "a session that has no service yet": ["_runtime_scripts/reconcile-fleet.sh: (top)"],
}


def _shell_parts(path):
    """The script's functions by name, and the rest of it as ``(top)``, without the lines that are comments."""
    parts, name = {}, "(top)"
    for line in path.read_text().splitlines():
        begins = re.match(r"(\w+)\(\) *[({]", line)
        name = begins[1] if begins else name
        if not line.lstrip().startswith("#"):
            parts[name] = parts.get(name, "") + line + "\n"
        if re.match(r"[)}]", line) or begins and re.search(r"[)}]\s*$", line):
            name = "(top)"
    return parts


def _uses(text, doors):
    """Where the text first acts on a service, by itself or through one of the doors, or None."""
    named = "|".join(rf'/{re.escape(door)}"' if door.endswith(".sh") else rf"\b{door}\b" for door in sorted(doors))
    found = re.search(f"{ACTS.pattern}|{named}" if doors else ACTS.pattern, text)
    return found and found.start()


def _doors(scripts):
    """The functions of supervisor.sh and lib-common.sh that stop or start a service, by what they run and call, and
    the scripts that do so and don't ask."""
    parts = {name: text for script in ("supervisor.sh", "lib-common.sh")
             for name, text in _shell_parts(scripts / script).items() if name != "(top)"}
    parts.update({path.name: "".join(_shell_parts(path).values()) for path in scripts.glob("*.sh")
                  if path.name not in {"supervisor.sh", "lib-common.sh", "keepalive.sh", "fleet-memory-check.sh"}})
    doors = set()
    while more := {name for name, text in parts.items() if name not in doors and _uses(text, doors) is not None}:
        doors |= more
    return doors


def _python_parts(package, *names):
    """Every function, method and other top-level piece of the modules that hold one of these names."""
    for path in package.rglob("*.py"):
        text = path.read_text()
        for node in ast.parse(text).body if any(name in text for name in names) else ():
            for part in node.body if isinstance(node, ast.ClassDef) else [node]:
                yield f"{path.relative_to(package)}: {getattr(part, 'name', '(top)')}", part


def _calls(part):
    return [(node, ast.unparse(node.func).rpartition(".")[2]) for node in ast.walk(part) if isinstance(node, ast.Call)]


def _who_acts(package):
    """Each place that stops or starts a service or records a stop, and what it calls before that."""
    scripts, found = package / "_runtime_scripts", {}
    doors = _doors(scripts)
    for path in scripts.rglob("*.sh"):
        for name, text in _shell_parts(path).items() if path.name not in {"supervisor.sh", "lib-common.sh"} else ():
            at = _uses(text, doors)
            if at is not None:
                found[f"{path.relative_to(package)}: {name}"] = set(re.findall(r"\w+", text[:at]))
    verbs = {door for door in doors if not door.endswith(".sh")}
    for place, part in _python_parts(package, "stop_request", "_activate", *verbs, *ADAPTER_ACTIONS):
        acts = [node.lineno for node in ast.walk(part) if isinstance(node, ast.Constant) and node.value in verbs
                or isinstance(node, ast.Name) and node.id == "_activate"
                or isinstance(node, ast.Attribute) and (
                    node.attr in ADAPTER_ACTIONS or ast.unparse(node) == "stop_request.ask")]
        if acts:
            found[place] = {name for node, name in _calls(part) if node.lineno < min(acts)}
    return found


def test_every_place_that_stops_or_starts_a_bot_asks_for_the_note_or_says_why_not():
    found = _who_acts(PACKAGE)
    allowed = {place for places in DOES_NOT_ASK.values() for place in places}
    new = sorted(found.keys() - ASKS.keys() - allowed)
    assert not new, ("these stop or start a bot: let them ask for its note first (heed_note, or bot_left_alone in a "
                     f"script) and name them in ASKS, or say in DOES_NOT_ASK why they don't: {new}")
    assert sorted((ASKS.keys() | allowed) - found.keys()) == []  # gone from the code, so gone from here
    assert {place: ask in found[place] for place, ask in ASKS.items()} == dict.fromkeys(ASKS, True)


def test_only_the_websites_stop_goes_past_the_note():
    past = {place for place, part in _python_parts(PACKAGE, "past_note", "record_fleet_stop")
            for node, name in _calls(part)
            if name == "record_fleet_stop" or {"past_note", "past_notes"} & {how.arg for how in node.keywords}}
    assert past == {"plane/team_running.py: stop", "fleet_stop.py: stop_fleet"}  # the second hands on what it was given


def test_a_new_place_that_forgets_to_ask_is_found(tmp_path):  # noqa: F811
    scripts = tmp_path / "_runtime_scripts"
    scripts.mkdir()
    (scripts / "supervisor.sh").write_text(
        'svc_again() {\n    systemctl --user restart "$1"\n}\nsvc_over() {\n    svc_again "$1"\n}\n'
        "svc_look() {\n    :\n}\n")
    (scripts / "lib-common.sh").write_text("")
    (scripts / "later.sh").write_text("# svc_again\nsvc_look a\nagain() {\n    svc_over a\n}\n"
                                      "if bot_left_alone a; then exit; fi\nsvc_again a\n")
    (scripts / "last.sh").write_text('"$LIB_DIR/later.sh" a\n')
    (tmp_path / "later.py").write_text(
        'def again(adapter):\n    adapter.call("svc_over")\n    heed_note()\n\n\n'
        'def look(adapter):\n    adapter.call("svc_look")\n\n\n'
        "def start(adapter):\n    effect(adapter.activation_start)\n\n\n"
        "class Later:\n    def stop(self):\n        bot_operations.heed_note()\n        stop_request.ask(self)\n")
    found = _who_acts(tmp_path)
    assert {place: bool({"heed_note", "bot_left_alone"} & asked) for place, asked in found.items()} == {
        "_runtime_scripts/later.sh: again": False, "_runtime_scripts/later.sh: (top)": True,
        "_runtime_scripts/last.sh: (top)": False, "later.py: again": False, "later.py: start": False,
        "later.py: stop": True}
