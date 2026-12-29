"""Selected reload refreshes plugins and marks live sessions without composing units."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import time

import pytest


REPO = Path(__file__).resolve().parent.parent


def _kill_session(process):
    """SIGKILL the process group a test started with ``start_new_session=True``.

    Run in a test's ``finally``, where the group is often already killed and
    reaped, so a group that is already gone is not an error (#2077)."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # ESRCH; EPERM on a macOS runner (#2077)
        pass


def _script_host(tmp_path: Path):
    root = tmp_path / "data"
    native = tmp_path / "native"
    native.mkdir()
    root.mkdir()
    for name in ("reload-fleet.sh", "lib-common.sh", "cli-context.sh", "supervisor.sh"):
        target = native / name
        target.write_bytes((REPO / "claudlobby/_runtime_scripts" / name).read_bytes())
        target.chmod(0o755)
    tools = tmp_path / "tools"
    tools.mkdir()
    calls = tmp_path / "calls"
    (tools / "claude").write_text(
        f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{calls}"\n'
        'if [ "${SLOW_PLUGIN:-0}" = 1 ]; then touch "$STEP_MARKER"; sleep 30; fi\n')
    (tools / "claude").chmod(0o755)
    (tools / "tmux").write_text('#!/bin/bash\ncase "$*" in *"-t lead"*) exit 0;; esac\nexit 1\n')
    (tools / "tmux").chmod(0o755)
    (tools / "claudlobby").write_text(f'#!/bin/bash\nprintf "CLI %s\\n" "$*" >> "{calls}"\nexit 2\n')
    (tools / "claudlobby").chmod(0o755)
    bots = root / "local" / "demo" / "runtime" / "bots"
    for bot in ("lead", "worker", "residue"):
        directory = bots / bot
        directory.mkdir(parents=True)
        (directory / "bot.conf").write_text(f'export BOT_SERVICE="demo-{bot}"\n')
    env = {**os.environ, "HOME": str(tmp_path / "home"), "PATH": f'{tools}:{os.environ["PATH"]}',
           "CLAUDLOBBY_ROOT": str(root), "CLAUDLOBBY_NATIVE_DIR": str(native),
           "CLAUDLOBBY_CLI": str(tools / "claudlobby"), "CLAUDLOBBY_INSTALLATION": str(tmp_path / "installation"),
           "CLAUDLOBBY_NATIVE_ADMITTED": "1",
           "CLAUDLOBBY_FLEET": "demo", "CLAUDE_BIN": str(tools / "claude"),
           "CLAUDLOBBY_NATIVE_PYTHON": str(Path(os.sys.executable)),
           "PLANE_EMIT_DISABLED": "1", "TMUX_TMPDIR": str(tmp_path / "tmux")}
    args = (str(native / "reload-fleet.sh"), "--admitted-runtime", "--fleet", "demo",
            "--bots-dir", str(bots), "--plugin", "claudna@Claudfather", "--bot", "lead",
            "--bot", "worker")
    return root, bots, calls, env, args


@pytest.mark.parametrize("with_plugin", [True, False])
def test_selected_reload_only_marks_running_selected_bot(tmp_path, with_plugin):
    root, bots, calls, env, args = _script_host(tmp_path)
    if not with_plugin:
        # Live macOS canary: Bash 3.2 nounset rejects an empty array expansion.
        index = args.index("--plugin")
        args = args[:index] + args[index + 2:]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr + (root / "state/reload-fleet.log").read_text()
    assert result.stdout.splitlines() == ["marked\tlead"] + (
        ["refreshed\tclaudna@Claudfather"] if with_plugin else [])
    assert (calls.read_text().splitlines() if calls.exists() else []) == (
        ["plugin update --scope user claudna@Claudfather"] if with_plugin else [])
    assert (bots / "lead/data/.reload-pending").exists()
    assert not (bots / "worker/data/.reload-pending").exists()
    assert not (bots / "residue/data/.reload-pending").exists()
    assert "plugin refresh OK" in (root / "state/reload-fleet.log").read_text()


def test_timer_entry_dispatches_selected_public_command_only(tmp_path):
    root, bots, calls, env, args = _script_host(tmp_path)
    result = subprocess.run((args[0], "demo"), env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2  # the fake CLI exits 2 after recording argv
    assert calls.read_text().splitlines() == [f"CLI --root {root} --fleet demo fleet reload"]
    assert not (root / "state/reload-fleet.log").exists()
    assert not (bots / "lead/data/.reload-pending").exists()


@pytest.mark.parametrize("change", [{"CLAUDLOBBY_RELEASE_ID": "wrong"},
                                     {"CLAUDLOBBY_FLEET": "other"}])
def test_reload_refuses_mismatched_selected_context_before_effect(tmp_path, change):
    root, bots, calls, env, args = _script_host(tmp_path)
    result = subprocess.run(args, env={**env, **change}, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert not calls.exists()
    assert not (bots / "lead/data/.reload-pending").exists()
    assert not (root / "state/reload-fleet.log").exists()


@pytest.mark.parametrize("broken, says, names", [
    ("folder", "selected bot reload path is missing or redirected: worker", ["worker"]),
    ("socket", "selected bot has no private tmux socket: worker", ["worker"]),
    ("plugin", "claude plugin update claudna@Claudfather failed (exit 3)", []),
])
def test_the_alert_of_a_reload_names_the_bot_that_stopped_it(tmp_path, broken, says, names):
    """#1585: a cause that is about one bot passes its name on, so `event list --bot` finds it. The alert's own door
    has its tests in test_alert_names_its_bots.py."""
    _root, bots, _calls, env, args = _script_host(tmp_path)
    raised = tmp_path / "raised"
    with (tmp_path / "native/lib-common.sh").open("a") as library:
        library.write('\nemit_failure_alert() { printf "%s\\n" "$@" >> "$RAISED"; }\n')
    if broken == "folder":
        (bots / "worker").rename(bots / "elsewhere")
    elif broken == "socket":
        (bots / "worker/bot.conf").write_text("")
    else:
        (tmp_path / "tools/claude").write_text("#!/bin/bash\nexit 3\n")
    result = subprocess.run(args, env={**env, "RAISED": str(raised)}, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1, result.stderr
    told = raised.read_text().splitlines()
    assert told[:2] == [str(bots), "reload_failed"] and told[2].startswith(says) and told[3:] == names


def test_killed_plugin_refresh_is_raised_once_by_next_selected_run(tmp_path):
    root, _bots, _calls, env, args = _script_host(tmp_path)
    marker = tmp_path / "plugin-entered"
    process = subprocess.Popen(args, env={**env, "SLOW_PLUGIN": "1", "STEP_MARKER": str(marker)},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "selected reload never reached plugin refresh"
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=10)
    finally:
        _kill_session(process)
        process.communicate(timeout=10)
    inflight = root / "state/reload-fleet.inflight" / f"demo.{process.pid}"
    log = root / "state/reload-fleet.log"
    assert inflight.is_file()
    assert "reload_failed" not in log.read_text()
    resumed = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
    assert resumed.returncode == 0, resumed.stderr
    failures = [line for line in log.read_text().splitlines() if "reload_failed:" in line]
    assert len(failures) == 1 and f"pid {process.pid}" in failures[0]
    assert "claude plugin update" in failures[0]
    assert not inflight.exists()


def test_next_reload_does_not_claim_live_or_other_fleet_inflight(tmp_path):
    root, _bots, _calls, env, args = _script_host(tmp_path)
    inflight = root / "state/reload-fleet.inflight"
    inflight.mkdir(parents=True)
    live = subprocess.Popen(["/bin/bash", "-c", "exec -a reload-fleet.sh sleep 30"])
    try:
        own = inflight / f"demo.{live.pid}"
        other = inflight / "demo.x.999999"
        for path in (own, other):
            path.write_text("started=fixture\nstep=claude plugin update\n")
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr
        assert own.exists() and other.exists()
        assert "reload_failed" not in (root / "state/reload-fleet.log").read_text()
    finally:
        live.kill()
        live.wait(timeout=5)


def test_an_orphaned_reload_lock_child_starts_no_further_step(tmp_path):
    root, _bots, calls, env, args = _script_host(tmp_path)
    marker = tmp_path / "first-plugin-entered"
    claude = Path(env["CLAUDE_BIN"])
    claude.write_text(claude.read_text().replace("sleep 30", "sleep 2"))
    args = (*args, "--plugin", "second@Claudfather")
    process = subprocess.Popen(args, env={**env, "SLOW_PLUGIN": "1", "STEP_MARKER": str(marker)},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "selected reload never reached its first plugin"
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        time.sleep(2.2)  # the lock child finishes that plugin after its parent is gone
        log = (root / "state/reload-fleet.log").read_text()
        assert "step: claude plugin update claudna@Claudfather" in log
        assert "step: claude plugin update second@Claudfather" not in log
        assert "second@Claudfather" not in calls.read_text()
        assert (root / "state/reload-fleet.inflight" / f"demo.{process.pid}").exists()
        resumed = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
        assert resumed.returncode == 0, resumed.stderr
        assert len([line for line in (root / "state/reload-fleet.log").read_text().splitlines()
                    if "reload_failed:" in line]) == 1
    finally:
        _kill_session(process)
        process.communicate(timeout=10)


def test_session_cleanup_kills_a_live_group_and_tolerates_a_gone_one(monkeypatch):
    """#2077: a test's ``finally`` kills the group it started, often after the
    group was already killed and its leader reaped. That second kill has never
    failed a Linux CI run; on macOS runners it has answered EPERM, which the
    cleanup raised, failing a test whose assertions had passed. Why macOS
    answers EPERM there is not established, and the race cannot be produced on
    demand, so EPERM is injected."""
    live = subprocess.Popen(["sleep", "30"], start_new_session=True)
    _kill_session(live)
    assert live.wait(timeout=10) == -signal.SIGKILL  # it still kills a live group
    _kill_session(live)  # its only member is reaped: this kernel's own answer

    def eperm(_pgid, _sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", eperm)
    _kill_session(live)  # what the macOS runner answered for an already-killed group


@pytest.mark.parametrize("marker", [None, "0"])
def test_git_reload_requires_boolean_recursion_marker_before_effect(tmp_path, marker):
    root, bots, calls, env, args = _script_host(tmp_path)
    if marker is None:
        env.pop("CLAUDLOBBY_NATIVE_ADMITTED")
    else:
        env["CLAUDLOBBY_NATIVE_ADMITTED"] = marker
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert not calls.exists() and not (root / "state/reload-fleet.log").exists()
    assert not (bots / "lead/data/.reload-pending").exists()
