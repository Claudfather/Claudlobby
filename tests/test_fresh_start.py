"""#2713: `bot start --fresh`, the way out for a bot whose start refuses to continue.

A start that cannot continue the retained session refuses, and its service manager
retries it: a Linux unit sits `activating` between tries, or `failed`, and a
launchd job relaunches on every failed exit. A start takes the fresh path a
restart takes (#2696): it renews the receipt last before the effect, starts the
unit, and proves that SessionStart confirmed the new identity. A job still loaded
with no ready session is first stopped as `bot stop` stops it, so the command is
`bot stop` then `bot start --fresh` in one. A plain start of such a job still
refuses, as before.
"""

import os
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from claudlobby import bot_operations, native_session
from claudlobby.__main__ import main
from claudlobby.standalone.supervision_runtime import RuntimeEvidenceError
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_bot_operations import LEFT_BEHIND, _worker_cli, stop_leaves_processes


def _older_bot(bot_dir):
    """A bot from before receipts, whose launch refuses (the refusal production saw)."""
    native_session._path(bot_dir).unlink()
    (bot_dir / "data/.spawn").touch()


def _launchd(worker, monkeypatch, between):
    """The worker as a launchd job that relaunches on every failed exit, with no session
    ready until the enroll starts it. ``between`` is where the relaunch loop is:
    "running" (start-bot.sh is refusing), "not running", or "waiting to relaunch",
    whose list row has no PID (inactive) while the inventory reads its print, spawn
    scheduled, as activating (#2713)."""
    native, host = worker.native, worker.host

    def observed(_root, _declarations, _adapter, target, installed_path):
        assert target == native.target
        rows = (SimpleNamespace(path=str(installed_path)),) if installed_path.exists() else ()
        active = host.states[target].split()[-1]
        if between == "waiting to relaunch" and rows and active == "inactive":
            active = "activating"
        return SimpleNamespace(installed=rows, properties=(("ActiveState", active),))
    monkeypatch.setattr(bot_operations, "_observed", observed)
    from claudlobby.operation_context import resolve_operation_scope
    destination, _ = resolve_operation_scope(root=worker.root, fleet="example")
    original = bot_operations._current_bot_binding(
        worker.root, bot_operations.GitCurrentRuntime(
            worker.installation, worker.host.snapshot["revision"],
            worker.host.snapshot["fingerprint"], worker.host.snapshot),
        destination, "worker", native)
    native.manager = "Darwin"
    native.target = f"user/{os.getuid()}/com.example.worker"
    monkeypatch.setattr(bot_operations, "_current_bot_binding", lambda *_a, **_k: replace(
        original, manager="Darwin", entry={**original.entry, "target": native.target}))
    call = native.call

    def started(function, *args, **kwargs):
        result = call(function, *args, **kwargs)
        if function == "svc_bot_enroll_exact":
            native.session = "ready"
        return result
    native.call = started
    host.states[native.target] = ("unchanged loaded active" if between == "running"
                                  else "unchanged loaded inactive")
    native.session = "unknown"


@pytest.mark.parametrize("left", ["stopped", "failed", "activating", "relaunching"])
@pytest.mark.parametrize("receipt", ["retained", "older bot"])
def test_a_fresh_start_of_a_bot_that_is_down_starts_a_new_session(
        cold, monkeypatch, capsys, left, receipt):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    native, target = worker.native, worker.native.target
    bot_dir = worker.root / "runtime/bots/worker"
    if left == "stopped":
        assert worker.call("bot", "stop", "worker", "--now")["data"]["state"] == "stopped"
    elif left == "relaunching":
        # The unit is mid-start (start-bot.sh is running), so no session is ready.
        native.session = "unknown"
    else:
        worker.host.states[target] = f"enabled loaded {left}"
    original = native_session.read(bot_dir)
    if receipt == "older bot":
        _older_bot(bot_dir)
    before = list(native.actions)
    started = worker.call("bot", "start", "worker", "--fresh")["data"]
    assert started["state"] == "running" and started["changed"] is True
    assert started["handoff"] == "fresh_session"
    renewed = native_session.read(bot_dir)
    assert renewed["session_id"] != original["session_id"] and renewed["pending"] is False
    if receipt == "retained":
        # The fresh session's resume reads the handoff of the session it replaced (#2924).
        assert native_session.predecessor(bot_dir, renewed["session_id"]) == original["session_id"]
    # A job still loaded with no ready session is stopped first, as bot stop stops it.
    stopped_first = left in {"activating", "relaunching"}
    assert native.actions == before + ["stop"] * stopped_first + ["start"]
    assert worker.host.states[target] == "enabled loaded active"


@pytest.mark.parametrize("between", ["running", "not running", "waiting to relaunch"])
def test_a_fresh_start_of_a_relaunching_launchd_job_stops_it_then_starts_fresh(
        cold, monkeypatch, capsys, between):  # noqa: F811
    """No session is ready anywhere in launchd's relaunch loop. A fresh start stops the
    job as bot stop does, then starts the new session. A plain start of the same job
    still refuses before any effect: indeterminate while it reads running or not
    running, and activating, use bot stop then bot start, while it waits to relaunch."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    _launchd(worker, monkeypatch, between)
    native = worker.native
    bot_dir = worker.root / "runtime/bots/worker"
    receipt = native_session._path(bot_dir).read_bytes()
    original = native_session.read(bot_dir)["session_id"]

    if between == "waiting to relaunch":
        refused = worker.call("bot", "start", "worker", expected=4)
        assert refused["error"]["code"] == "conflict"
        assert "activating; use bot stop worker --now, then bot start worker" in refused["error"]["message"]
    else:
        refused = worker.call("bot", "start", "worker", expected=6)
        assert refused["error"]["code"] == "unavailable"
    assert native.actions == []
    assert native_session._path(bot_dir).read_bytes() == receipt

    started = worker.call("bot", "start", "worker", "--fresh")["data"]
    assert started["state"] == "running" and started["changed"] is True
    assert started["handoff"] == "fresh_session"
    assert native.actions == ["stop", "start"]
    renewed = native_session.read(bot_dir)
    assert renewed["session_id"] != original and renewed["pending"] is False
    assert native_session.predecessor(bot_dir, renewed["session_id"]) == original


def test_a_fresh_start_whose_stop_leaves_the_session_exiting_answers_as_the_stop_door(
        cold, monkeypatch, capsys):  # noqa: F811
    """The stop-first leg removed the unit, but processes its session started are still
    in the unit's cgroup when the stop's wait ends (#2981). The answer is the stop
    door's own, temporary and retryable, and its hint names the command as it was run,
    --fresh included, so run as written it does what was asked. Nothing was renewed or
    started; once the session has gone, the same command starts the fresh session."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    native = worker.native
    bot_dir = worker.root / "runtime/bots/worker"
    worker.host.states[native.target] = "enabled loaded activating"
    receipt = native_session._path(bot_dir).read_bytes()

    def quiet_refuses(*_args, **kwargs):
        raise RuntimeEvidenceError("svc_activation_quiet", kwargs["target"], "native refusal (3)")
    monkeypatch.setattr(bot_operations, "assert_quiescent", quiet_refuses)
    native.cgroup_members = 2
    left = "worker's stopped session is still exiting: 2 processes left in its unit's cgroup; this is temporary"
    for outcome in ("unknown", "unattempted"):  # the stop-first leg, then a run again too soon
        body = worker.call("bot", "start", "worker", "--fresh", expected=6)
        error, data = body["error"], body["data"]
        assert (error["code"], error["retryable"], error["message"]) == ("unavailable", True, left)
        assert "then run bot start worker --fresh again" in error["hint"]
        assert (data["session"], data["remaining_processes"], data["native_outcome"]) == ("exiting", 2, outcome)
        assert native.actions == ["stop"]
        assert native_session._path(bot_dir).read_bytes() == receipt
    monkeypatch.setattr(bot_operations, "assert_quiescent", lambda *_a, **_k: None)
    started = worker.call("bot", "start", "worker", "--fresh")["data"]
    assert started["handoff"] == "fresh_session" and native.actions == ["stop", "start"]


def test_a_fresh_start_whose_stop_is_refused_says_why_and_names_the_way_out(
        cold, monkeypatch, capsys):  # noqa: F811
    """The stop-first leg is refused before any effect. The answer keeps that reason, as a
    refused stop does, and its hint names bot stop, then bot start --fresh, not bot
    restart, which refuses the failed or activating unit a refusing start leaves. Nothing
    was stopped, and the receipt was not renewed."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    native = worker.native
    bot_dir = worker.root / "runtime/bots/worker"
    worker.host.states[native.target] = "enabled loaded activating"
    receipt = native_session._path(bot_dir).read_bytes()
    call = native.call

    def disenroll_refused(function, *args, **kwargs):
        if function == "svc_bot_disenroll_exact":  # refused before its bootout or stop
            return subprocess.CompletedProcess([function], 3, "", "")
        return call(function, *args, **kwargs)
    native.call = disenroll_refused
    body = worker.call("bot", "start", "worker", "--fresh", expected=6)
    error = body["error"]
    assert (error["code"], error["retryable"]) == ("unavailable", False)
    assert error["message"] == ("bot start --fresh could not first stop the job that has no ready "
                                "session: svc_bot_disenroll_exact refused before a native effect (rc 3)")
    assert "bot stop worker --now, then bot start worker --fresh" in error["hint"]
    assert "use bot restart" not in error["hint"]
    assert body["data"]["native_outcome"] == "unattempted"
    assert native.actions == []
    assert native_session._path(bot_dir).read_bytes() == receipt


def test_a_fresh_start_whose_stop_leaves_processes_names_them(cold, monkeypatch, capsys):  # noqa: F811
    """The stop-first leg ran and left processes: nothing is started, the answer names them,
    and the way out it gives works."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    native = worker.native
    worker.host.states[native.target] = "enabled loaded activating"
    stop_leaves_processes(worker, monkeypatch)
    body = worker.call("bot", "start", "worker", "--fresh", expected=6)
    assert body["error"]["message"] == ("bot start --fresh could not first stop the job that has no "
                                        f"ready session: {LEFT_BEHIND}")
    assert body["error"]["hint"] == ("run bot stop worker --now again, then bot start worker --fresh, or keepalive "
                                     "starts the bot again; if the stop refuses again, inspect what is left")
    assert native.actions == []
    worker.call("bot", "stop", "worker", "--now")
    worker.call("bot", "start", "worker", "--fresh")
    assert native.actions == ["stop", "start"]


def test_bot_stop_boots_out_a_launchd_job_waiting_to_relaunch(cold, monkeypatch, capsys):  # noqa: F811
    """The inventory reads the waiting job as activating, and the stop takes it out as
    for any loaded job; a fresh start afterwards starts the bot that is down."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    _launchd(worker, monkeypatch, "waiting to relaunch")
    native = worker.native
    stopped = worker.call("bot", "stop", "worker", "--now")["data"]
    assert stopped["state"] == "stopped" and stopped["changed"] is True
    assert native.actions == ["stop"]
    assert worker.host.states[native.target] == "not-found not-found inactive"
    started = worker.call("bot", "start", "worker", "--fresh")["data"]
    assert started["handoff"] == "fresh_session" and native.actions == ["stop", "start"]


def test_the_fresh_start_says_it_started_a_fresh_session(cold, monkeypatch, capsys):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    worker.host.states[worker.native.target] = "enabled loaded activating"
    assert main(["--root", str(worker.root), "bot", "start", "worker", "--fresh"]) == 0
    assert "example/worker: started into a fresh session; readiness=bridge_ready" in capsys.readouterr().out


@pytest.mark.parametrize("left", ["failed", "activating", "relaunching"])
def test_a_plain_start_keeps_the_retained_session(cold, monkeypatch, capsys, left):  # noqa: F811
    """Without --fresh nothing renews and nothing is stopped: a failed unit starts on the
    same session, and an activating or mid-start one still refuses as before."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    bot_dir = worker.root / "runtime/bots/worker"
    if left == "relaunching":
        worker.native.session = "unknown"
    else:
        worker.host.states[worker.native.target] = f"enabled loaded {left}"
    original = native_session.read(bot_dir)["session_id"]
    if left == "failed":
        started = worker.call("bot", "start", "worker")["data"]
        assert started["handoff"] == "not_applicable" and worker.native.actions == ["start"]
    elif left == "activating":
        refused = worker.call("bot", "start", "worker", expected=4)
        assert "activating" in refused["error"]["message"] and worker.native.actions == []
    else:
        refused = worker.call("bot", "start", "worker", expected=6)
        assert refused["error"]["code"] == "unavailable" and worker.native.actions == []
    assert native_session.read(bot_dir)["session_id"] == original


def test_a_fresh_start_of_a_running_bot_points_at_a_fresh_restart(cold, monkeypatch, capsys):  # noqa: F811
    """A start leaves a running session alone, so --fresh there would be ignored: it is
    refused before any effect, and the receipt is not renewed."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    receipt = native_session._path(worker.root / "runtime/bots/worker").read_bytes()
    refused = worker.call("bot", "start", "worker", "--fresh", expected=4)
    assert refused["error"]["code"] == "conflict"
    assert "bot restart --fresh" in refused["error"]["message"]
    assert worker.native.actions == []
    assert native_session._path(worker.root / "runtime/bots/worker").read_bytes() == receipt
