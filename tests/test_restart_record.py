"""A restart through our own commands leaves one row on the plane: who asked, why, and for which session (#1583).

The worker CLI of tests/test_bot_operations.py over its stand-in computer: no bot is started or stopped.
tests/test_start_cause.py has the cause that each start records by itself.
"""
import json
import os
import signal
import time
from uuid import UUID

import pytest

from claudlobby import bot_operations, fleet_operations
from claudlobby.__main__ import main
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _plane_rows, _worker_cli
from tests.test_start_cause import BOOT, _bash, _bot, _start


@pytest.fixture
def worker(cold, monkeypatch, capsys):  # noqa: F811
    monkeypatch.delenv("CLAUDLOBBY_START_CAUSE", raising=False)
    return _worker_cli(cold, monkeypatch, capsys)


def _called_by(monkeypatch, worker, bot):
    """What a bot's own session carries; the command checks it before it takes the bot for its caller."""
    for name, value in (("CLAUDLOBBY_ROOT", worker.root), ("FLEET_ROOT", worker.root),
                        ("CLAUDLOBBY_INSTALLATION", worker.installation.directory), ("FLEET_NAME", "example"),
                        ("BOT_ID", bot), ("BOT_DIR", worker.root / "runtime/bots" / bot)):
        monkeypatch.setenv(name, str(value))


def _said(rows):
    """Each row's event, its bot and its words; the request's own ID is checked and left out."""
    said = []
    for row in rows:
        data = dict(row["payload"]["data"]["data"])
        assert str(UUID(data["request_id"])) == data.pop("request_id")
        said.append((row["payload"]["event"], row["payload"]["subject"], data))
    return said


def _restarted(by="operator", cause="operator", fresh=False, ready=True, bot="worker"):
    return "bot_restarted", f"bot:example/{bot}", {"by": by, "cause": cause, "fresh": fresh, "ready": ready}


@pytest.mark.parametrize("flags, fresh", [((), False), (("--fresh",), True)], ids=["the-same-session", "fresh"])
def test_a_restart_records_who_asked_and_whether_the_session_is_new(worker, monkeypatch, flags, fresh):
    rows = _plane_rows(monkeypatch)
    done = worker.call("bot", "restart", "worker", *flags)["data"]
    assert done["state"] == "running" and done["recording"] == "committed"
    assert _said(rows) == [_restarted(fresh=fresh)]


@pytest.mark.parametrize("given, cause", [("weekly", "weekly"), ("", "operator"), ("By somebody", "unattributed")],
                         ids=["a-word", "none", "no-word"])
def test_the_lead_is_named_and_the_cause_is_the_one_its_start_records(worker, monkeypatch, given, cause):
    """The caller is the one the command has checked. The cause comes from the environment, and only as one word."""
    rows = _plane_rows(monkeypatch)
    _called_by(monkeypatch, worker, "manager")
    monkeypatch.setenv("CLAUDLOBBY_START_CAUSE", given)
    worker.call("bot", "restart", "worker")
    assert _said(rows) == [_restarted(by="bot:example/manager", cause=cause)]


@pytest.mark.parametrize("caller, given, cause", [
    ("worker", "", "self"), ("worker", "rolling", "rolling"), ("worker", "weekly", "weekly"),
    ("manager", "", "operator"), (None, "", "operator"),
], ids=["the-bot-itself", "the-bot-itself-in-a-rolling-restart", "the-bot-itself-in-a-weekly-restart",
        "the-lead", "a-person"])
def test_the_start_and_the_restart_record_the_same_cause(worker, monkeypatch, tmp_path_factory, caller, given, cause):
    """`bot_restarted` comes from the command. The word it hands to the unit goes through the note at the bot's door
    and start-bot.sh's own lines into `bot_session_started`."""
    rows = _plane_rows(monkeypatch)
    if caller:
        _called_by(monkeypatch, worker, caller)
    monkeypatch.setenv("CLAUDLOBBY_START_CAUSE", given)
    if caller == "worker":  # as the child that outlives the session does it
        bot_operations.set_bot_running(root=worker.root, fleet="example", bot="worker", running=True, restart=True,
                                       _self_child=True)
    else:
        worker.call("bot", "restart", "worker")
    by = f"bot:example/{caller}" if caller else "operator"
    assert _said(rows) == [_restarted(by=by, cause=cause)]
    folder, handed = tmp_path_factory.mktemp("start"), worker.native.enroll_args[-1][4]
    bot = _bot(folder)
    noted = _bash(folder, 'svc_start_cause_note "$BOT" "$HANDED"', BOT=bot, HANDED=handed)
    assert (noted.returncode, noted.stderr) == (0, "")
    assert _start(folder, bot, boot=BOOT) == {"cause": cause, "conversation": "resume"}


@pytest.mark.parametrize("cold", [{"builder": "testing"}], indirect=True, ids=["two-workers"])
def test_a_sweep_leaves_a_row_for_each_bot_with_the_same_caller(worker, monkeypatch):
    rows = _plane_rows(monkeypatch)
    _called_by(monkeypatch, worker, "manager")
    worker.native.session = "absent"  # nothing to carry on, so the stand-in needs no second session
    restart = fleet_operations.set_bot_running

    def of_one(*, bot, **how):
        worker.native.target = f"com.example.{bot}.service"
        return restart(bot=bot, **how)
    monkeypatch.setattr(fleet_operations, "set_bot_running", of_one)
    done = worker.call("fleet", "restart", "--workers")["data"]["completed"]
    assert sorted((bot["bot"], bot["recording"]) for bot in done) == [("builder", "committed"), ("worker", "committed")]
    assert sorted(_said(rows), key=lambda row: row[1]) == [
        _restarted(by="bot:example/manager", bot=bot) for bot in ("builder", "worker")]


@pytest.mark.parametrize("readiness", ["unexpected", "no-token"])
def test_a_restart_whose_new_session_is_not_proved_is_on_record_as_such(worker, monkeypatch, readiness):
    rows = _plane_rows(monkeypatch)
    worker.native.readiness = readiness
    failed = worker.call("bot", "restart", "worker", expected=6)
    assert worker.native.actions == ["start"] and failed["data"]["recording"] == "committed"
    assert _said(rows) == [_restarted(ready=False)]


def test_a_start_and_a_restart_refused_before_its_effect_leave_no_such_row(worker, monkeypatch):
    rows = _plane_rows(monkeypatch)
    worker.call("bot", "stop", "worker", "--now")
    refused = worker.call("bot", "restart", "worker", expected=4)
    assert "de-enrolled" in refused["error"]["message"] and "recording" not in refused["data"]
    worker.native.readiness = "unexpected"
    assert "recording" not in worker.call("bot", "start", "worker", expected=6)["data"]
    assert [row["payload"]["event"] for row in rows] == ["bot_stopped"]


def test_a_plane_that_refuses_the_row_stops_no_restart_and_the_answer_says_so(worker, monkeypatch, capsys):
    _plane_rows(monkeypatch, refuse=True)
    done = worker.call("bot", "restart", "worker")["data"]
    assert done["state"] == "running" and done["recording"] == "degraded"
    for command in (("bot", "restart", "worker"), ("fleet", "restart", "--workers")):
        assert main(["--root", str(worker.root), *command]) == 0
        assert "The restart's plane row did not land" in capsys.readouterr().out
    assert worker.native.actions == ["start"] * 3
    worker.native.readiness = "unexpected"
    for command in (("bot", "restart", "worker"), ("fleet", "restart", "--workers")):
        failed = worker.call(*command, expected=6)
        assert failed["data"]["recording"] == "degraded"
        assert failed["error"]["message"].endswith("; the restart's plane row did not land")


@pytest.mark.parametrize("readiness, status", [("bridge-ready", "complete"), ("unexpected", "incomplete")],
                         ids=["it-came-up", "it-did-not"])
def test_a_bots_own_restart_is_on_record_though_the_session_that_asked_is_gone(
        worker, monkeypatch, capsys, readiness, status):
    """The bot's session and the command it ran, as two processes of one group. The restart ends the whole group, as
    the real one ends the session, and the row can only be written after that. It is read back from the plane."""
    _called_by(monkeypatch, worker, "worker")
    worker.native.readiness = readiness
    own, native_call = {}, worker.native.call

    def ends_the_session(function, *args, **kwargs):
        done = native_call(function, *args, **kwargs)
        if function == "svc_bot_enroll_exact":
            os.killpg(own["session"], signal.SIGKILL)
        return done
    monkeypatch.setattr(worker.native, "call", ends_the_session)
    session = os.fork()
    if session == 0:
        try:
            os.setsid()
            own["session"] = os.getpid()
            if os.fork() == 0:
                asked = bot_operations.set_bot_running(root=worker.root, fleet="example", bot="worker",
                                                       running=True, restart=True)
                os._exit(0 if asked.state == "requested" else 1)
            os.wait()
            signal.alarm(60)
            signal.pause()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(session, 0)[1]) == -signal.SIGKILL
    log, deadline = worker.root / "runtime/bots/worker/logs/startup.log", time.monotonic() + 30
    while time.monotonic() < deadline and '"status":' not in log.read_text():
        time.sleep(0.05)
    outcome, = [json.loads(line) for line in log.read_text().splitlines() if '"status":' in line]
    assert (outcome["status"], outcome["recording"]) == (status, "committed")
    row, = worker.call("event", "list", "--bot", "worker", "--type", "bot_restarted")["data"]["items"]
    assert row["severity"] == "notice" and str(UUID(row["data"].pop("request_id")))
    assert ("bot_restarted", "bot:example/worker", row["data"]) == _restarted(
        by="bot:example/worker", cause="self", ready=status == "complete")
    assert main(["--root", str(worker.root), "event", "list", "--bot", "worker"]) == 0
    line, = [line for line in capsys.readouterr().out.splitlines() if "bot_restarted" in line]
    came_up = "true" if status == "complete" else "false"
    assert line.split("\t")[2:] == ["worker", "bot_restarted", "lifecycle",
                                    f"by=bot:example/worker fresh=false ready={came_up} cause=self"]
