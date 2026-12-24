"""`bot stop` lets a bot finish its step; `--now` does not (bot_stop.py).

The worker CLI of tests/test_bot_operations.py over its fake computer: no bot is started or
stopped. ``native.look`` is what the look finds running (tests/test_stop_look.py has the look).
"""
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from claudlobby import bot_operations, bot_stop, planned_restart, stop_request
from claudlobby.activation_state import ActivationError
from tests.conftest import constructed_env
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import _plane_rows, _worker_cli

LABEL = "com.example.worker"


@pytest.fixture
def worker(cold, monkeypatch, capsys):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    worker.rows = _plane_rows(monkeypatch)
    worker.dir = worker.root / "runtime/bots/worker"
    (worker.dir / "data").mkdir(exist_ok=True)
    (worker.dir / "data/.observed").touch()
    worker.request = lambda: stop_request.read_request(worker.root, LABEL)
    worker.ask = lambda **how: stop_request.ask(worker.root, LABEL, **{
        "request_id": "earlier", "fleet": "example", "bot": "worker", "mode": "after_step", "by": "operator", **how})
    return worker


def _events(worker):
    return [row["payload"]["event"] for row in worker.rows]


def test_a_bot_with_nothing_running_stops_in_the_same_call(worker):
    data = worker.call("bot", "stop", "worker", "--reason", "parked")["data"]
    assert (data["state"], data["changed"]) == ("stopped", True) and "waits_for" not in data
    assert worker.native.actions == ["stop"] and worker.request() is None
    record = json.loads((worker.dir / "data/.stopped").read_text())
    assert (record["by"], record["reason"]) == ("operator", "parked")
    assert _events(worker) == ["bot_stopped"]


@pytest.mark.parametrize("found, waits_on", [
    ("step", None), ("queued_message", None), ("background_command\tnpm", "npm"), ("background_command", None),
    ("compaction", None), ("unsent_message", None), ("unreadable_screen", None)])
def test_a_busy_bot_is_left_alone_and_stopped_once_when_it_is_done(worker, found, waits_on):
    worker.native.look = found
    data = worker.call("bot", "stop", "worker", "--reason", "parked")["data"]
    assert (data["state"], data["waits_for"], data.get("waits_on")) == ("stopping", found.split("\t")[0], waits_on)
    assert data["native_outcome"] == "unattempted" and data["runtime_state"] == "unknown"
    assert worker.native.actions == [] and not (worker.dir / "data/.stopped").exists()
    waiting = worker.request()
    assert (waiting.waits_for, waiting.waits_on, waiting.begun) == (data["waits_for"], waits_on, False)
    # The every-minute job looks again: still busy, then done.
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopping"
    worker.native.look = "none"
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopped"
    assert worker.native.actions == ["stop"] and worker.request() is None
    record = json.loads((worker.dir / "data/.stopped").read_text())
    assert (record["request_id"], record["reason"]) == (waiting.request_id, "parked")
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["outcome"] == "none_pending"
    assert _events(worker) == ["bot_stopped"]


def test_now_cuts_the_step_and_ends_a_stop_that_waits(worker):
    worker.native.look = "step"
    worker.call("bot", "stop", "worker")
    worker.native.calls.clear()
    assert worker.call("bot", "stop", "worker", "--now")["data"]["state"] == "stopped"
    assert "svc_stop_look" not in worker.native.calls
    assert worker.native.actions == ["stop"] and worker.request() is None and _events(worker) == ["bot_stopped"]


def test_a_stop_changed_to_now_during_the_look_does_not_wait(worker):
    def look():
        worker.ask(request_id="other", mode="now")
        return "step"
    worker.native.look = look
    assert worker.call("bot", "stop", "worker")["data"]["state"] == "stopped"
    assert worker.native.actions == ["stop"]


def test_a_bot_that_is_not_running_is_never_looked_at(worker):
    worker.call("bot", "stop", "worker", "--now")
    worker.native.calls.clear()
    worker.native.look = "step"
    assert worker.call("bot", "stop", "worker")["data"]["state"] == "stopped"
    assert "svc_stop_look" not in worker.native.calls and worker.request() is None


def test_cancel_takes_back_a_waiting_stop_and_never_one_that_began(worker):
    worker.native.look = "step"
    worker.call("bot", "stop", "worker")
    assert worker.call("bot", "stop", "worker", "--cancel")["data"]["outcome"] == "cancelled"
    assert worker.call("bot", "stop", "worker", "--cancel")["data"]["outcome"] == "none_pending"
    worker.ask()
    stop_request.begin(worker.root, LABEL, request_id="earlier", mode="after_step")
    assert worker.call("bot", "stop", "worker", "--cancel")["data"]["outcome"] == "begun"
    assert worker.native.actions == []


def test_a_cancel_that_lands_during_the_look_keeps_the_bot_running(worker):
    def look():
        stop_request.cancel(worker.root, LABEL, by="operator")
        return "none"
    worker.native.look = look
    data = worker.call("bot", "stop", "worker")["data"]
    assert data["state"] == "running" and data["changed"] is False
    assert worker.native.actions == [] and not (worker.dir / "data/.stopped").exists()


def test_start_takes_back_an_older_stop_and_the_bot_carries_on(worker):
    worker.native.look = "step"
    worker.call("bot", "stop", "worker")
    data = worker.call("bot", "start", "worker")["data"]
    assert (data["state"], data["changed"], data["stop_withdrawn"]) == ("running", False, True)
    assert worker.request() is None and worker.native.actions == []
    assert "stop_withdrawn" not in worker.call("bot", "start", "worker")["data"]


def test_a_start_pressed_during_the_look_beats_the_older_stop(worker):
    """The look holds the lifecycle lock, so that start is told that another command runs."""
    def look():
        refused = worker.call("bot", "start", "worker", expected=4)
        assert refused["error"]["retryable"] is True
        assert refused["data"]["stop_withdrawn"] is True and "is taken back" in refused["error"]["message"]
        return "none"
    worker.ask()
    worker.native.look = look
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "running"
    assert worker.native.actions == [] and worker.request() is None


def test_a_start_refused_for_another_reason_still_says_that_the_stop_is_gone(worker, monkeypatch):
    worker.ask()

    def refused(*_args, **_kwargs):
        raise ActivationError("mutation requires a managed Git installation")
    monkeypatch.setattr(bot_operations, "mutation_admission", refused)
    answer = worker.call("bot", "start", "worker", expected=4)
    assert answer["data"]["stop_withdrawn"] is True and "is taken back" in answer["error"]["message"]
    assert worker.request() is None and worker.native.actions == []


@pytest.mark.parametrize("alive", [True, False])
def test_a_start_refused_by_a_newer_stop_does_not_say_that_the_stop_is_gone(worker, monkeypatch, alive):
    """The older stop is taken back, a newer one lands before the start has the bot."""
    worker.ask()
    admit, give_way = bot_operations.mutation_admission, bot_operations._give_way

    def pressed(*args, **kwargs):
        worker.ask(request_id="newer")
        return (admit if alive else give_way)(*args, **kwargs)
    if alive:
        monkeypatch.setattr(bot_operations, "mutation_admission", pressed)
    else:
        worker.call("bot", "stop", "worker", "--now")
        worker.ask()
        monkeypatch.setattr(bot_operations, "_give_way", pressed)
    refused = worker.call("bot", "start", "worker", expected=4)
    assert "stop_withdrawn" not in refused["data"] and "taken back" not in refused["error"]["message"]
    assert worker.request().request_id == "newer"


def test_a_stop_at_once_needs_no_room_for_its_record(worker, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(stop_request, "ask", full)
    worker.native.look = "step"
    worker.call("bot", "stop", "worker", expected=6)
    with monkeypatch.context() as scoped:
        scoped.setattr(planned_restart, "active", lambda *_a, **_k: {"by": "update"})
        assert "updating" in worker.call("bot", "stop", "worker", "--now", expected=4)["error"]["message"]
    assert worker.native.actions == []
    assert worker.call("bot", "stop", "worker", "--now")["data"]["state"] == "stopped"


def test_a_stop_goes_on_after_a_restore_changed_the_permissions(worker):
    worker.ask()
    folder, lock = worker.root / "state/stop-requests", worker.root / "state/bot-lifecycle.lock"
    lock.touch(0o600)
    folder.chmod(0o755), lock.chmod(0o644)
    assert worker.call("bot", "stop", "worker", "--now")["data"]["state"] == "stopped"
    assert (folder.stat().st_mode & 0o777, lock.stat().st_mode & 0o777) == (0o700, 0o600)


def test_a_lock_or_folder_others_can_change_is_refused_with_what_to_run(worker):
    worker.ask()
    folder, lock = worker.root / "state/stop-requests", worker.root / "state/bot-lifecycle.lock"
    lock.touch(0o600)
    lock.chmod(0o664)
    refused = worker.call("bot", "stop", "worker", "--now", expected=4)
    assert "chmod 600" in refused["error"]["message"]
    lock.chmod(0o600), folder.chmod(0o775)
    assert "chmod 700" in worker.call("bot", "stop", "worker", "--now", expected=6)["error"]["message"]
    assert "chmod 700" in worker.call("bot", "start", "worker", expected=4)["error"]["message"]
    assert worker.native.actions == [] and folder.stat().st_mode & 0o777 == 0o775


def test_a_refused_stop_that_was_written_all_the_same_is_taken_back(worker, monkeypatch):
    ask = stop_request.ask

    def broken(*args, **kwargs):
        ask(*args, **kwargs)
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(stop_request, "ask", broken)
    worker.call("bot", "stop", "worker", expected=6)
    assert worker.request() is None and worker.native.actions == []


def test_a_start_that_cannot_tell_does_not_hide_its_own_error(tmp_path, monkeypatch):
    def gone(**_kwargs):
        raise KeyError("worker")
    monkeypatch.setattr(stop_request, "any_on_record", lambda _root: True)
    monkeypatch.setattr(bot_operations, "resolve_operation_scope", gone)
    assert bot_operations._is_stopping(tmp_path, "example", "worker") is True


def test_a_bot_cannot_hurry_a_stop_that_a_person_asked_for_and_is_told_so(worker, monkeypatch):
    lead = bot_stop._scope(worker.root, "example", "worker").manager
    worker.ask()
    worker.native.look = "step"
    for name, value in {"FLEET_NAME": "example", "BOT_ID": lead, "FLEET_ROOT": worker.root,
                        "BOT_DIR": worker.root / "runtime/bots" / lead, "CLAUDLOBBY_ROOT": worker.root,
                        "CLAUDLOBBY_INSTALLATION": worker.installation.directory}.items():
        monkeypatch.setenv(name, str(value))
    refused = worker.call("bot", "stop", "worker", "--now", expected=4, use_root=False)
    assert "a bot cannot change that; it is not down yet" in refused["error"]["message"]
    assert (refused["data"]["state"], refused["data"]["waits_for"]) == ("stopping", "step") and worker.native.actions == []
    assert refused["error"]["retryable"] is False and "--cancel" not in refused["error"]["hint"]
    old = time.time() - 700
    os.utime(worker.dir / "data/.observed", (old, old))
    with bot_operations._operation_lock(worker.root, "bot start"):
        refused = worker.call("bot", "stop", "worker", "--now", expected=4, use_root=False)
    assert "a bot cannot change that" in refused["error"]["message"] and refused["data"]["nobody_looks"] is True
    assert "Tell a person" in refused["error"]["hint"]
    assert worker.call("bot", "stop", "worker", use_root=False)["data"]["stopping_fixed"] is True
    assert (worker.request().mode, worker.request().by) == ("after_step", "operator")
    worker.ask(mode="now")  # now the person wants it at once: the bot is told the same, and cannot take it back
    with bot_operations._operation_lock(worker.root, "bot start"):
        hint = worker.call("bot", "stop", "worker", "--now", expected=4, use_root=False)["error"]["hint"]
    assert "a bot cannot take it back" in hint and "--cancel" not in hint


def test_a_begun_stop_is_never_offered_a_cancel(worker):
    worker.ask()
    stop_request.begin(worker.root, LABEL, request_id="earlier", mode="after_step")
    with bot_operations._operation_lock(worker.root, "bot start"):
        assert worker.call("bot", "stop", "worker")["data"]["stopping_begun"] is True
        hint = worker.call("bot", "stop", "worker", "--now", expected=4)["error"]["hint"]
    assert "bot start worker" in hint and "--cancel" not in hint


@pytest.mark.parametrize("command", ["handoff", "compact"])
def test_a_stopping_bot_is_asked_for_nothing_and_the_answer_says_why(worker, command):
    worker.ask()
    worker.native.calls.clear()
    refused = worker.call("bot", command, "worker", expected=4)
    assert "a stop is on record for worker" in refused["error"]["message"]
    assert not {"svc_activation_handoff", "svc_bot_control_exact"} & set(worker.native.calls)
    assert not (worker.dir / "data" / bot_operations._HANDOFF_REQUEST).exists()


@pytest.mark.parametrize("running", [True, False], ids=["restart", "start"])
def test_a_stop_pressed_while_the_bot_is_brought_back_wins(worker, monkeypatch, running):
    if not running:
        worker.call("bot", "stop", "worker", "--now")
    worker.native.actions.clear()
    call = worker.native.call

    def pressed(function, *args, **kwargs):
        if function == "svc_activation_bot_fence":
            worker.ask()
        return call(function, *args, **kwargs)
    monkeypatch.setattr(worker.native, "call", pressed)
    refused = worker.call("bot", "restart" if running else "start", "worker", expected=4)
    assert "worker is stopping" in refused["error"]["message"] and worker.native.actions == []
    assert worker.request().request_id == "earlier"


def test_a_restart_gives_way_to_a_waiting_stop_even_while_it_waits_for_the_step(worker, monkeypatch):
    worker.ask()
    refused = worker.call("bot", "restart", "worker", expected=4)
    assert "worker is stopping" in refused["error"]["message"]
    worker.call("bot", "stop", "worker", "--cancel")
    worker.native.native_idle = False
    monkeypatch.setattr(bot_operations, "_HANDOFF_CAPTURE_POLL_S", 0)
    looks = []
    call = worker.native.call

    def pressed(function, *args, **kwargs):
        if function == "svc_bot_native_session":
            looks.append(function)
            if len(looks) == 3:
                worker.ask()
        return call(function, *args, **kwargs)
    monkeypatch.setattr(worker.native, "call", pressed)
    refused = worker.call("bot", "restart", "worker", expected=4)
    assert "worker is stopping" in refused["error"]["message"] and worker.native.actions == []


def test_every_command_names_itself_in_the_lock(worker, monkeypatch):
    """The command that is refused meanwhile reads it there (#2228)."""
    commands = ("start", "restart", "handoff", "compact", "stop")
    call, lock, held = worker.native.call, worker.root / "state/bot-lifecycle.lock", set()
    lock.touch(0o600)

    def look(*args, **kwargs):
        held.add(lock.read_text().partition(", since")[0])
        return call(*args, **kwargs)
    monkeypatch.setattr(worker.native, "call", look)
    for command in commands:
        worker.call("--fleet", "example", "bot", command, "worker")
    assert held - {""} == {f"bot {command} of example/worker" for command in commands}


def test_a_stop_behind_another_command_is_on_record_and_comes_next(worker):
    with bot_operations._operation_lock(worker.root, "bot start", "alpha", "lead"):
        data = worker.call("bot", "stop", "worker")["data"]
        assert (data["state"], data["waits_for"]) == ("stopping", "other_command")
        # --now promises a bot that is down, so it says that it is not down yet.
        refused = worker.call("bot", "stop", "worker", "--now", expected=4)
        assert refused["data"]["state"] == "stopping" and refused["error"]["retryable"] is True
        assert "(bot start of alpha/lead, since " in refused["error"]["message"]
        assert "nobody_looks" not in refused["data"]
        assert worker.request().waits_for == "other_command" and worker.request().looked_ns
        old = time.time() - 700
        os.utime(worker.dir / "data/.observed", (old, old))
        assert worker.call("bot", "stop", "worker", "--now", expected=4)["data"]["nobody_looks"] is True
    assert worker.native.actions == [] and worker.request().mode == "now"
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopped"


@pytest.mark.parametrize("flags, expected", [((), 0), (("--now",), 4)])
def test_a_stop_during_an_update_waits_for_the_update(worker, monkeypatch, flags, expected):
    monkeypatch.setattr(planned_restart, "active", lambda *_a, **_k: {"by": "update"})
    body = worker.call("bot", "stop", "worker", *flags, expected=expected)
    assert (body["data"]["state"], body["data"]["waits_for"]) == ("stopping", "update")
    assert worker.native.actions == [] and worker.request() is not None
    monkeypatch.undo()


def test_a_stop_refused_before_it_did_anything_leaves_nothing_behind(worker, monkeypatch):
    call = worker.native.call

    def refuse(function, *args, **kwargs):
        if function == "svc_bot_disenroll_exact":
            import subprocess
            return subprocess.CompletedProcess([function], 3, "", "")
        return call(function, *args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(worker.native, "call", refuse)
        worker.call("bot", "stop", "worker", expected=6)
        assert worker.request() is None and not (worker.dir / "data/.stopped").exists()
        # One that was already waiting still waits, and its step is still its own.
        worker.ask()
        worker.call("bot", "stop", "worker", "--carry-out", expected=6)
        assert (worker.request().begun, worker.request().waits_for) == (False, "failed_try")
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopped"


@pytest.mark.parametrize("again", [{"mode": "now"}, {"by": "operator"}], ids=["now", "plain"])
def test_a_refused_stop_leaves_the_one_that_somebody_joined(worker, again):
    def look():
        worker.ask(request_id="other", **again)
        raise OSError("the look failed")
    worker.native.look = look
    worker.call("bot", "stop", "worker", expected=6)
    assert worker.request() is not None and worker.native.actions == []


def test_a_stop_refused_with_no_unit_is_not_left_begun(worker, monkeypatch):
    worker.call("bot", "stop", "worker", "--now")

    def alive(*_a, **_k):
        raise bot_operations.BotLifecycleError("bot native/session quiescence is unavailable", unavailable=True)
    monkeypatch.setattr(bot_operations, "_confirm_stopped", alive)
    worker.call("bot", "stop", "worker", expected=6)
    assert worker.request() is None
    worker.ask()  # one already waiting goes on waiting, and can be taken back
    worker.call("bot", "stop", "worker", "--carry-out", expected=6)
    assert worker.request().begun is False
    stop_request.begin(worker.root, LABEL, request_id="earlier", mode="after_step")
    worker.call("bot", "stop", "worker", "--carry-out", expected=6)
    assert worker.request().begun is True  # an earlier try took the unit away


def test_a_start_asked_for_before_the_stop_gives_way_to_it(worker):
    before = time.time_ns()
    worker.ask()
    with pytest.raises(bot_operations.BotLifecycleError, match="after this start") as refused:
        bot_operations.set_bot_running(root=worker.root, fleet="example", bot="worker", running=True, _asked_ns=before)
    assert refused.value.skip_reason == "stopping" and worker.request() is not None


@pytest.mark.parametrize("after", ["the first effect", "the unit file"])
def test_a_stop_cut_short_is_finished_by_the_next_look_under_the_same_id(worker, monkeypatch, after):
    call = worker.native.call

    def cut(function, *args, **kwargs):
        if function == "svc_bot_disenroll_exact":
            if after == "the unit file":
                call(function, *args, **kwargs)
            raise OSError("the computer went away")
        return call(function, *args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(worker.native, "call", cut)
        worker.call("bot", "stop", "worker", expected=6)
    begun = worker.request()
    assert begun.begun is True
    refused = worker.call("bot", "restart", "worker", expected=4)  # nothing brings it back meanwhile
    assert "worker is stopping" in refused["error"]["message"]
    worker.native.look = "step"  # past the point of no return: no second look
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["state"] == "stopped"
    assert worker.request() is None
    assert json.loads((worker.dir / "data/.stopped").read_text())["request_id"] == begun.request_id


def test_the_minute_job_lends_its_authority_to_nobody(worker):
    worker.ask(by="bot:example/worker")
    assert worker.call("bot", "stop", "worker", "--carry-out")["data"]["outcome"] == "cancelled"
    assert worker.native.actions == [] and worker.request() is None
    lead = bot_stop._scope(worker.root, "example", "worker").manager
    worker.ask(by=f"bot:example/{lead}")
    worker.call("bot", "stop", "worker", "--carry-out")
    assert json.loads((worker.dir / "data/.stopped").read_text())["by"] == f"bot:example/{lead}"


def test_it_says_when_nobody_will_finish_the_stop(worker):
    worker.native.look = "step"
    assert "nobody_looks" not in worker.call("bot", "stop", "worker")["data"]
    old = time.time() - 700
    for name in (".observed", ".spawn"):
        (worker.dir / "data" / name).touch()
        os.utime(worker.dir / "data" / name, (old, old))
    assert worker.call("bot", "stop", "worker")["data"]["nobody_looks"] is True
    (worker.dir / "data/.spawn").touch()  # just started: the first look is still to come
    assert "nobody_looks" not in worker.call("bot", "stop", "worker")["data"]


def test_what_a_person_reads(worker, capsys):
    from claudlobby.__main__ import main

    worker.native.look = "background_command\tnpm"
    assert main(["--root", str(worker.root), "bot", "stop", "worker"]) == 0
    out = capsys.readouterr().out
    assert "stopping after this step" in out and "npm, which it started, is still running" in out
    assert "bot stop worker --now" in out and "bot stop worker --cancel" in out
    assert main(["--root", str(worker.root), "bot", "stop", "worker", "--cancel"]) == 0
    assert "it keeps running" in capsys.readouterr().out


def test_status_shows_a_waiting_stop_in_the_same_words(worker, capsys):
    from claudlobby.commands.bot_runtime import stopping_lines
    from claudlobby.status import BotStatus, format_bot_detail, format_json, format_table

    worker.native.look = "background_command\tnpm"
    said = stopping_lines(bot_stop.stop_bot(root=worker.root, fleet="example", bot="worker"))
    assert "(asked " in said[0] and " by operator): npm, which it started, is still running." in said[0]
    row = BotStatus(name="worker", state="working", stopping=worker.request())
    line = said[0].removeprefix("example/worker: ")
    detail = format_bot_detail(row)
    assert line in detail and all(hint in detail for hint in said[1:])
    assert f"worker: {line}" in format_table([row], "example")
    silent = BotStatus(name="worker", stopping=worker.request(), stopping_nobody_looks=True)
    assert stop_request.NOBODY_LOOKS in format_bot_detail(silent)
    assert stop_request.NOBODY_LOOKS in format_table([silent], "example")
    told = json.loads(format_json([silent, BotStatus(name="other")], "example"))["bots"]
    assert [bot["stopping_waits_on"] for bot in told] == ["npm", None]
    assert [bot["stopping_nobody_looks"] for bot in told] == [True, None]
    worker.ask(request_id="2", mode="now")
    now = format_bot_detail(BotStatus(name="worker", stopping=worker.request()))
    assert "stopping as soon as it can" in now and "--now" not in now
    stop_request.begin(worker.root, LABEL, request_id=worker.request().request_id, mode="now")
    cut = format_bot_detail(BotStatus(name="worker", stopping=worker.request()))
    assert "being stopped now" in cut and "bot start worker" in cut and "--cancel" not in cut


@pytest.mark.parametrize("flag, left", [("--cancel", []), ("--now", ["stop"])])
def test_a_stop_that_cannot_be_read_is_ended_as_the_status_says(worker, flag, left):
    worker.ask()
    stop_request.request_path(worker.root, LABEL).write_text("{")
    assert stop_request.on_record(worker.root, worker.dir) == stop_request.UNREADABLE
    worker.call("bot", "stop", "worker", flag)
    assert worker.request() is None and worker.native.actions == left


def test_the_minute_job_carries_out_its_own_teams_stops_and_restarts_none_of_them(tmp_path):  # noqa: F811
    """From the folder of stops, so also for a bot whose service is already gone."""
    native = tmp_path / "native"
    native.mkdir()
    real = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
    shutil.copy(real / "keepalive-all.sh", native)
    (native / "keepalive.sh").write_text("#!/bin/bash\nexit 0\n")
    (native / "keepalive.sh").chmod(0o755)
    (native / "lib-common.sh").write_text(
        f'. "{real}/lib-common.sh"\nclaudlobby_cli() {{ printf "%s\\n" "$*" >> "$CALLS"; '
        '[ "${FAILS:-}" = "" ]; }\n')
    bots = tmp_path / "local/example/runtime/bots"
    for bot in ("worker", "other"):
        (bots / bot).mkdir(parents=True)
        (bots / bot / "bot.conf").write_text(f"BOT_SERVICE=com.example.{bot}\n")
    (tmp_path / "state").mkdir()
    for fleet, bot in (("example", "worker"), ("another", "other"), ("example", "gone")):
        stop_request.ask(tmp_path, f"com.{fleet}.{bot}", request_id="1", fleet=fleet, bot=bot, mode="after_step",
                         by="operator", reason='say "bot": "other"')
    calls = tmp_path / "calls"
    for fails in ("", "1"):
        calls.write_text("")
        done = subprocess.run(["/bin/bash", str(native / "keepalive-all.sh"), "example"], timeout=30,
                              env=constructed_env(CLAUDLOBBY_ROOT=tmp_path, HOME=tmp_path, CALLS=calls, FAILS=fails),
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        assert calls.read_text() == (f"--root {tmp_path} --fleet example --json bot stop worker --carry-out\n")


def test_nothing_restarts_a_bot_that_is_stopping(tmp_path):  # noqa: F811
    """keepalive's one restart door, for a session that died in its last step."""
    script = (Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/keepalive.sh").read_text()
    door = script[script.index("restart_bot_service() {"):]
    door = door[:door.index("\n}\n") + 3]
    run = lambda: subprocess.run(  # noqa: E731
        ["/bin/bash", "-c", 'ts_iso() { :; }; stop_is_waiting() { [ -e "$HOME/stopping" ]; }; _OS=Linux; '
         'svc_is_registered() { echo went on; return 1; }; LOG=/dev/null; TMUX_SOCKET=x; BOT_DIR=x\n' + door
         + "restart_bot_service dead"], env=constructed_env(HOME=tmp_path), capture_output=True, text=True, timeout=10)
    assert run().stdout == "went on\n"
    (tmp_path / "stopping").touch()
    assert run().stdout == ""
