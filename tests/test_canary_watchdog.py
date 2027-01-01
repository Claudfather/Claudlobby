"""Fault control and the lifetime of a single canary watchdog sweep."""
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
from types import SimpleNamespace

import pytest

from claudlobby.standalone.supervisor import UnitState
from claudlobby import canary
from claudlobby.canary_agent import (
    MANAGER_CONTROLS, DRAFT_TEXT, WORKER_EXIT, WORKER_IDLE, _manager_control,
)
from claudlobby.plane import daemon
from tests.conftest import constructed_env


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    base = tmp_path.resolve() / "private"
    base.mkdir(mode=0o700)
    monkeypatch.setattr(canary.Canary, "base", property(lambda _: base))
    instance = canary.Canary(secrets.token_hex(10))
    instance.mark()
    return instance


@pytest.mark.parametrize("action", ["crash", "tick", "servers", "clear", "manager"])
def test_no_exercise_without_publication(fixture, action, monkeypatch):
    monkeypatch.setattr(canary, "Adapter", lambda *_: pytest.fail("supervisor called"))
    with pytest.raises(canary.CanaryError, match="publication"):
        canary.exercise(fixture.id, action)


@pytest.mark.parametrize("action, options", [("crash", {"server": True}), ("clear", {"activity": True})])
def test_server_crash_and_idle_refuse_recurring_fault(fixture, monkeypatch, action, options):
    fixture.mark("a" * 64)
    (fixture.base / "repeat-exit").touch()
    monkeypatch.setattr(canary, "_published", lambda *_: (None, [], {}))
    with pytest.raises(canary.CanaryError, match="recurring fault"):
        canary.exercise(fixture.id, action, **options)
    assert (fixture.base / "repeat-exit").exists()


@pytest.mark.parametrize("bad, reason", [
    ("changed", "identity changed"), ("pending", "no confirmed current process"),
    ("reused", "no confirmed current process"), ("foreign", "identity changed"),
    ("symlink", "invalid canary server socket"), ("unloaded", "not enrolled"),
    ("shared", "not independent"),
])
def test_unproved_server_never_reaches_stop(fixture, monkeypatch, scratch_plane_env, bad, reason):
    import socket
    from claudlobby import native_session

    (fixture.install.data_root / "state").mkdir(parents=True)
    directory = scratch_plane_env.socket_dir()
    manager = directory / "manager"
    worker = directory / "worker"
    file = fixture.base / "unit"
    file.touch()
    rows = [("manager", file, "peer", manager), ("worker", file, "target", worker)]
    fixture.mark("a" * 64)

    class Reader:
        def unit_state(self, path, target):
            if bad == "unloaded" and target == "target":
                return UnitState("unchanged", "unloaded", "inactive")
            return UnitState("unchanged", "loaded", "active")

    def read(bot):
        worker = bot.name == "worker"
        return {"session_id": bot.name, "pending": worker and bad == "pending",
                "process": bot.name, "provider_start": "old" if worker and bad == "reused" else "live"}

    def provider(bot, account, live):
        if bad == "changed" and bot.name == "worker":
            worker.unlink()
            worker.touch()
        return {"sessionId": "other" if bad == "foreign" and bot.name == "worker" else bot.name}

    monkeypatch.setattr(canary, "Adapter", lambda _: Reader())
    monkeypatch.setattr(canary, "_published", lambda *_: (None, rows, {}))
    monkeypatch.setattr(native_session, "read", read)
    monkeypatch.setattr(native_session, "_binding", lambda receipt, *args: receipt)
    monkeypatch.setattr(native_session, "_provider_session", provider)
    monkeypatch.setattr(native_session, "observe", lambda adapter, bot, *args, **kw: {
        "process": bot.name, "process_start": "live"})
    with socket.socket(socket.AF_UNIX) as peer, socket.socket(socket.AF_UNIX) as listener:
        peer.bind(str(manager))
        if bad == "symlink":
            worker.symlink_to(manager)
        elif bad == "shared":
            rows[1] = ("worker", file, "target", manager)
        else:
            listener.bind(str(worker))
        with pytest.raises(canary.CanaryError, match=reason):
            canary.exercise(fixture.id, "crash", server=True)


def test_server_fault_excludes_private_cli_replacement_through_stop(fixture, monkeypatch):
    from claudlobby.bot_operations import BotLifecycleError, _operation_lock

    fixture.mark("a" * 64)
    root = fixture.install.data_root
    (root / "state").mkdir(parents=True)
    binding = root / "worker", fixture.prefix + ".worker", Path("/tmp")
    calls = []

    def competing_restart():
        with pytest.raises(BotLifecycleError, match="another bot lifecycle operation"):
            with _operation_lock(root, "bot start"):
                pytest.fail("replacement admitted")

    def observe(*args, require_current):
        assert require_current
        competing_restart()
        calls.append("verified")
        return {}, binding

    class Adapter:
        def stop_private_server(self, *args):
            from claudlobby.standalone.supervisor import ActivationResult
            assert args == binding
            competing_restart()  # after verification, at the effect boundary
            calls.append("stop_private_server")
            return ActivationResult(True, 0)

    monkeypatch.setattr(canary, "Adapter", lambda _: Adapter())
    monkeypatch.setattr(canary, "_published", lambda *_: (None, [], {}))
    monkeypatch.setattr(canary, "_servers", observe)
    with _operation_lock(root, "bot start"), pytest.raises(BotLifecycleError):
        canary.exercise(fixture.id, "crash", server=True)
    assert not calls
    canary.exercise(fixture.id, "crash", server=True)
    assert calls == ["verified", "stop_private_server"]
    with _operation_lock(root, "bot start"):
        pass  # released after the single effect


def test_activity_reset_refuses_a_fixture_without_the_idle_pipe(fixture, monkeypatch):
    fixture.mark("a" * 64)
    monkeypatch.setattr(canary, "_published", lambda *_: (None, [], {}))
    with pytest.raises(canary.CanaryError, match="held or stalled"):
        canary.exercise(fixture.id, "clear", activity=True)


def test_draft_requires_the_legacy_control_pipe(fixture, monkeypatch):
    fixture.mark("a" * 64)
    monkeypatch.setattr(canary, "_published", lambda *_: (None, [], {}))
    with pytest.raises(canary.CanaryError, match="legacy"):
        canary.exercise(fixture.id, "manager", control="hold-draft")


@pytest.mark.parametrize("command, mode, text, queued", [
    ("discard-draft", None, DRAFT_TEXT, False),
    ("discard-draft", "draft", DRAFT_TEXT, True),
    ("ignore-input", None, "typed", False),
    ("ignore-input", None, "", True),
    ("ignore-input", "draft", DRAFT_TEXT, False),
    ("accept-input", "ignoring", "", True),
    ("hide-prompt", None, "typed", False),
    ("hide-prompt", None, "", True),
    ("hide-prompt", "draft", DRAFT_TEXT, False),
    ("accept-input", "blank", "", True),
])
def test_manager_control_spares_pending_and_queued_input(command, mode, text, queued, capsys):
    pending = bytearray(text.encode())
    receipts = io.StringIO()
    assert _manager_control(MANAGER_CONTROLS[command], pending, mode, queued, receipts) == mode
    assert receipts.getvalue() == "manager control refused\n"
    assert pending == text.encode()
    assert not capsys.readouterr().out


def test_hidden_prompt_clears_the_screen_until_input_resumes(capsys):
    pending = bytearray()
    receipts = io.StringIO()
    mode = _manager_control(MANAGER_CONTROLS["hide-prompt"], pending, None, False, receipts)
    assert mode == "blank"
    assert capsys.readouterr().out == "\x1b[2J\x1b[H"
    assert _manager_control(MANAGER_CONTROLS["accept-input"], pending, mode, False, receipts) is None
    assert capsys.readouterr().out == "\x1b[2J\x1b[H> "
    assert receipts.getvalue().splitlines() == ["prompt hidden", "prompt drawn"]


def _fifo_reader(path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0)


def test_draft_commands_queue_in_request_order_while_the_receiver_is_busy(fixture, monkeypatch):
    fixture.mark("a" * 64)
    monkeypatch.setattr(canary, "_published", lambda *_: (None, [], {}))
    pipe = fixture.base / "manager-control"
    os.mkfifo(pipe)
    with _fifo_reader(pipe) as reader:
        for command in ("discard-draft", "hold-draft"):
            canary.exercise(fixture.id, "manager", control=command)
        assert reader.read(3) == b"dh"


@pytest.mark.parametrize("control, name, token", [
    (WORKER_EXIT, "worker-exit", b"x"), (WORKER_IDLE, "worker-idle", b"i"),
    (MANAGER_CONTROLS["hold-draft"], "manager-control", b"h"),
    (MANAGER_CONTROLS["discard-draft"], "manager-control", b"d"),
    (MANAGER_CONTROLS["ignore-input"], "manager-control", b"i"),
    (MANAGER_CONTROLS["hide-prompt"], "manager-control", b"b"),
    (MANAGER_CONTROLS["accept-input"], "manager-control", b"a")])
def test_offline_control_requires_a_live_reader_on_the_private_fifo(fixture, control, name, token):
    path = fixture.base / name
    path.write_text("untouched")
    with pytest.raises(canary.CanaryError, match="control"):
        canary._request_control(fixture, control)
    assert path.read_text() == "untouched"
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(OSError):
        canary._request_control(fixture, control)
    with _fifo_reader(path) as reader:
        canary._request_control(fixture, control)
        assert reader.read(2) == token


def test_interrupted_controller_cannot_release_a_live_sweeps_lease(fixture):
    # The process inherits the open file description. Even after the
    # controller closes its copy, down must refuse until that last copy closes.
    with fixture.locked() as lock:
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            env=constructed_env(), pass_fds=(lock,), stdin=subprocess.PIPE, start_new_session=True)
    try:
        with pytest.raises(BlockingIOError):
            with fixture.locked():
                pytest.fail("acquired during a sweep")
    finally:
        child.communicate(timeout=10)
    with fixture.locked():
        assert child.returncode == 0


def test_sweep_rejects_a_foreign_launcher_before_execution(fixture, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_k: pytest.fail("executed"))
    row = dict(fleet="canary", phase="producers", enroll=True,
               admission=dict(mode="oneshot", unit=fixture.prefix + ".keepalive",
                              argv=[str(Path(sys.executable))]))
    with fixture.locked() as lock, pytest.raises(canary.CanaryError, match="unbound"):
        canary._sweep(fixture, row, lock)


def test_sweep_timeout_drains_the_group_and_releases_the_lease(fixture, monkeypatch):
    import time

    # A descendant inherits both the fixture lease and the output stream.
    # A timeout must end the entire group, even if that child outlives its parent.
    fixture.install.cli.parent.mkdir(parents=True)
    fixture.install.data_root.mkdir()
    fixture.install.cli.write_text("#!/bin/sh\nsleep 10 &\nwait\n")
    fixture.install.cli.chmod(0o700)
    row = dict(fleet="canary", phase="producers", enroll=True,
               working_directory=str(fixture.install.data_root), environment={"PATH": os.defpath},
               admission=dict(mode="oneshot", unit=fixture.prefix + ".keepalive",
                              argv=[str(fixture.install.cli)]))
    monkeypatch.setattr(canary, "SWEEP_TIMEOUT", 0.25)
    started = time.monotonic()
    with fixture.locked() as lock, pytest.raises(canary.CanaryError, match="timed out"):
        canary._sweep(fixture, row, lock)
    with fixture.locked():
        assert time.monotonic() - started < 10


@pytest.mark.parametrize("bots", [canary.BOTS, ("manager",)])
def test_linux_registration_is_private_exact_and_idempotent(fixture, monkeypatch, bots):
    from claudlobby.standalone.supervisor import ActivationResult

    monkeypatch.setenv("HOME", str(fixture.base / "home"))
    native = canary.Native("Linux", "", fixture.base, (fixture.base,))
    files = list(native.files(fixture))
    directory = Path.home() / ".config/systemd/user"
    # The first pulse can precede any watchdog sweep. Simulate successful
    # native starts and require the private links before _start returns.
    monkeypatch.setattr(daemon, "probe_daemon_info", lambda _: {
        "cli": str(fixture.install.cli), "root": str(fixture.install.data_root)})
    monkeypatch.setattr(canary.Canary, "command", lambda *_: {"state": "running"})
    def enroll(source, file, target):
        assert (file, target) == files[-1][1:3]
        assert source == fixture.install.data_root / "runtime/_host/timers" / file.name
        return ActivationResult(True, 0)

    started = canary._start(fixture, SimpleNamespace(bot_enroll=enroll), native, bots=bots)
    assert tuple(started) == bots
    expected = {path for bot, path, _, _ in files if bot}
    assert {entry.readlink() for entry in directory.iterdir()} == expected
    canary._register_linux_bots(native.manager, files)
    assert {entry.readlink() for entry in directory.iterdir()} == expected
    wrong = directory / files[0][1].name
    wrong.unlink()
    wrong.write_text("unowned")
    with pytest.raises(canary.CanaryError, match="unexpected bot registration"):
        canary._register_linux_bots(native.manager, files)
    assert wrong.read_text() == "unowned"


def test_sweep_runs_with_the_frozen_unit_and_private_login_defaults(fixture, monkeypatch):
    monkeypatch.setenv("UNRELATED_SETTING", "outside")
    fixture.install.cli.parent.mkdir(parents=True)
    fixture.install.data_root.mkdir()
    fixture.install.cli.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$PWD" "$HOME" "$TMPDIR" "$PATH" "$UNIT_SETTING" "${UNRELATED_SETTING-unset}" > observed\n'
        'sleep 1\n')
    fixture.install.cli.chmod(0o700)
    row = dict(fleet="canary", phase="producers", enroll=True,
               working_directory=str(fixture.install.data_root),
               environment={"PATH": os.defpath, "UNIT_SETTING": "from-unit"},
               admission=dict(mode="oneshot", unit=fixture.prefix + ".keepalive",
                              argv=[str(fixture.install.cli)]))
    with fixture.locked() as lock:
        canary._sweep(fixture, row, lock)
    observed = (fixture.install.data_root / "observed").read_text().splitlines()
    assert observed == [str(fixture.install.data_root), str(fixture.base / "home"),
                        str(fixture.base / "tmp"), os.defpath, "from-unit", "unset"]


def test_worker_loss_needs_positive_socket_evidence(fixture, scratch_plane_env):
    import socket

    endpoint = scratch_plane_env.socket_dir() / "worker.sock"
    files = [("worker", None, fixture.prefix + ".worker", endpoint)]
    assert canary._worker_endpoint(files) == "absent"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        listener.listen()
        assert canary._worker_endpoint(files) == "unconfirmed"
    assert canary._worker_endpoint(files) == "refused"
    endpoint.unlink()
    endpoint.touch()
    assert canary._worker_endpoint(files) == "unconfirmed"


@pytest.mark.parametrize("rearmed", [False, True])
def test_clear_winning_after_open_cancels_the_pending_exit(fixture, monkeypatch, rearmed):
    from claudlobby import canary_agent

    fault = fixture.base / "repeat-exit"
    fault.touch(mode=0o600)
    lock = canary_agent.fcntl.flock

    def clear_before_lock(fd, flags):
        fault.unlink()
        if rearmed:
            fault.touch(mode=0o600)
        lock(fd, flags)

    monkeypatch.setattr(canary_agent.fcntl, "flock", clear_before_lock)
    with pytest.raises(FileNotFoundError):
        with canary_agent.locked_fault(fault):
            pytest.fail("the old fault still authorized an exit")
    if rearmed:
        assert not fault.read_bytes()


def test_rearming_during_the_launch_delay_does_not_inherit_an_exit(fixture):
    from claudlobby.canary_agent import locked_fault, open_fault

    fault = fixture.base / "repeat-exit"
    fault.touch(mode=0o600)
    generation = open_fault(fault)
    with locked_fault(fault) as (_, count):
        assert count == 0
        fault.unlink()
    fault.touch(mode=0o600)
    with pytest.raises(FileNotFoundError):
        with locked_fault(fault, generation):
            pytest.fail("the launch timer inherited the next fault")
    assert not fault.read_bytes()


def test_a_roster_read_that_straddles_a_change_is_done_again_and_not_forever(monkeypatch):
    from tests.scenarios import test_canary as canary

    reads = []

    def fleet(*args):
        reads.append(args)
        if len(reads) < 3:
            raise canary.ChangingInventory("launchd activity changed")
        return {"bots": [{"bot": "worker"}]}

    monkeypatch.setattr(canary.time, "sleep", lambda seconds: None)
    assert canary.roster(fleet) == {"worker": {"bot": "worker"}}
    assert reads == [("fleet", "reconcile")] * 3
    for tries in (1, 2):
        reads.clear()
        with pytest.raises(canary.ChangingInventory):
            canary.roster(fleet, tries=tries)
        assert len(reads) == tries


def test_only_reconcile_can_retry_inventory_transition(monkeypatch):
    from tests.scenarios.test_canary import ChangingInventory, result
    import json

    cause = "incomplete enrollment inventory: worker.plist: declared launchd activity changed during inventory"
    failure = {"ok": False, "data": {"cause": cause}, "error": {"message": cause}}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        [], 6, json.dumps(failure), ""))
    with pytest.raises(ChangingInventory):
        result("cli", {}, "fleet", "reconcile")
    with pytest.raises(AssertionError):
        result("cli", {}, "canary", "tick", "id")
    failure["data"]["cause"] = "unavailable"
    with pytest.raises(AssertionError):
        result("cli", {}, "fleet", "reconcile")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        [], 1, "", "launcher failed"))
    with pytest.raises(AssertionError, match="launcher failed"):
        result("cli", {}, "fleet", "reconcile")


@pytest.mark.parametrize("expected,observed", [
    ("lost", "absent"), ("lost", "ready"), ("ready", "ready"),
])
def test_slow_inventory_can_confirm_loss_but_never_extend_recovery(monkeypatch, expected, observed):
    from types import SimpleNamespace
    from tests.scenarios import test_canary as scenario

    now = 0
    reads = 0

    def fleet(*args):
        nonlocal now, reads
        assert args == ("fleet", "reconcile")
        reads += 1
        now = 46
        return {"bots": [{"bot": "worker", "session": observed, "native_active": "active"}]}

    monkeypatch.setattr(scenario, "time", SimpleNamespace(monotonic=lambda: now, sleep=lambda _: None))
    if observed == "absent":
        assert scenario.wait_for_session(fleet, expected, 45)["session"] == "absent"
    else:
        with pytest.raises(AssertionError):
            scenario.wait_for_session(fleet, expected, 45)
    assert reads == 1
