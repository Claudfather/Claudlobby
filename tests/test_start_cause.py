"""Every start records its cause.

start-bot.sh records one `bot_session_started` per session it starts, with
`cause` and `conversation` (`resume` or `fresh`). A unit runs start-bot.sh with
its own fixed environment, so the CLAUDLOBBY_START_CAUSE of whoever asked for
the start never reaches it that way: the supervisor verb that starts the unit
writes the cause, with this boot's ID, into data/.start-cause just before its
start call and removes it if that call fails. Both the typed supervisor
and svc_kick leave notes for start-bot.sh (start_cause_take). With no
cause, a systemd retry records `retry`, a start under a new boot ID records
`boot`, and any other start `unattributed`.

The typed supervisor's boot ID must match the shell's `host_boot_id`.
NRestarts comes from a `systemctl` stub on PATH. Each caller's cause is
pinned where that caller is driven: keepalive
in tests/test_supervisor_lifecycle.sh, the rolling and weekly restarts in
tests/test_rolling_restart.sh, `bot start` and `bot restart` in
tests/test_bot_operations.py, a bot's own restart in
tests/test_restart_record.py, and the host update's restore in
tests/test_update_services.py.
"""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
import re
import subprocess

import pytest

from claudlobby.plane.registries import SYSTEM_EVENT_SEVERITY
from claudlobby.standalone.supervision_inventory import Adapter
from tests.conftest import constructed_env
from tests.test_supervisor_same_result import GUI, JOB, SERVICE, SHOWN, setup_manager

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby" / "_runtime_scripts"
START_BOT = LIB / "start-bot.sh"
BOOT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_BOOT = "11111111-2222-3333-4444-555555555555"
HOST = platform.system()


def _bash(tmp_path: Path, script: str, *, os_name: str = "Linux", boot: str | None = BOOT,
          nrestarts: str = "0", **env) -> subprocess.CompletedProcess:
    """Run *script* after lib-common, with _OS forced to *os_name* and
    host_boot_id answering *boot* (None keeps the real reader). A systemctl
    stub answers NRestarts=*nrestarts* for any unit."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "systemctl"
    stub.write_text("#!/bin/sh\n"
                    f'printf "ActiveState=active\\nSubState=running\\nNRestarts={nrestarts}\\n"\n')
    stub.chmod(0o755)
    prelude = '. "$LIB/lib-common.sh"\n_OS="$FORCE_OS"\n'
    if boot is not None:
        prelude += "host_boot_id() { printf '%s' \"$FAKE_BOOT\"; }\n"
    child = constructed_env(PATH=f"{bindir}:{os.environ['PATH']}", HOME=tmp_path,
                            CLAUDLOBBY_ROOT=tmp_path, LIB=LIB, FORCE_OS=os_name,
                            FAKE_BOOT=boot or "", **env)
    return subprocess.run(["bash", "-c", prelude + script], env=child, cwd=tmp_path,
                          capture_output=True, text=True, timeout=30)


def _bot(tmp_path: Path) -> Path:
    bot = tmp_path / "bots" / "worker"
    (bot / "data").mkdir(parents=True, exist_ok=True)
    return bot


def _take(tmp_path: Path, *, caller: str | None = None, noted: str | None = None,
          spawn: str | None = None, **kwargs) -> str:
    """start_cause_take's answer for a bot whose data/.start-cause holds
    *noted* and whose data/.spawn holds *spawn* (None: no such file)."""
    bot = _bot(tmp_path)
    if noted is not None:
        (bot / "data/.start-cause").write_text(noted)
    if spawn is not None:
        (bot / "data/.spawn").write_text(spawn)
    env = {"BOT": bot, "BOT_SERVICE": "fixture-worker"}
    if caller is not None:
        env["CLAUDLOBBY_START_CAUSE"] = caller
    proc = _bash(tmp_path, 'start_cause_take "$BOT"', **env, **kwargs)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    # The note is one-shot: taken whatever it said.
    assert not (bot / "data/.start-cause").exists()
    return proc.stdout


@pytest.mark.parametrize("status", [0, 1])
def test_python_activation_notes_the_boot_before_dispatch(tmp_path, monkeypatch, status):
    from claudlobby.standalone.supervision_inventory import Adapter
    from claudlobby.standalone.supervisor_launchd import Launchd

    bot = _bot(tmp_path)
    file = tmp_path / "worker.plist"
    file.touch()
    note = bot / "data/.start-cause"
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Launchd)
    monkeypatch.setenv("SYSCTL_BIN", "fixture-sysctl")

    def run(argv, **kwargs):
        if argv == ["launchctl", "kickstart", "gui/501/worker"]:
            assert note.read_text() == f"update {BOOT}\n"
            return subprocess.CompletedProcess(argv, status, "", "")
        assert not note.exists()
        reply = {("launchctl", "manageruid"): "501", ("launchctl", "managername"): "Aqua",
                 ("launchctl", "list"): "PID Status Label\n- 0 worker",
                 ("fixture-sysctl", "-n", "kern.bootsessionuuid"): BOOT}
        return subprocess.CompletedProcess(argv, 0, reply[tuple(argv)] + "\n", "")

    result = Adapter(tmp_path, runner=run).activation_start(file, "gui/501/worker", str(bot), "update")
    assert result.attempted and result.returncode == status
    assert note.exists() == (status == 0)
    assert _take(tmp_path) == ("update" if status == 0 else "unattributed")


class TestTheCauseOfAStart:
    def test_a_direct_run_carries_its_callers_cause(self, tmp_path):
        assert _take(tmp_path, caller="watchdog") == "watchdog"

    def test_the_callers_cause_wins_over_a_note(self, tmp_path):
        assert _take(tmp_path, caller="watchdog", noted=f"operator {BOOT}\n") == "watchdog"

    @pytest.mark.parametrize("cause", ["operator", "rolling", "weekly", "update"])
    def test_a_note_from_this_boot_is_the_cause(self, tmp_path, cause):
        assert _take(tmp_path, noted=f"{cause} {BOOT}\n") == cause

    def test_a_note_without_its_newline_still_reads(self, tmp_path):
        assert _take(tmp_path, noted=f"update {BOOT}") == "update"

    def test_a_note_from_another_boot_is_not_this_starts(self, tmp_path):
        # Written before a reboot for a start that never came: this start is
        # the boot's, and the note is dropped.
        assert _take(tmp_path / "rebooted", noted=f"operator {OTHER_BOOT}\n",
                     spawn=f"{OTHER_BOOT}\n") == "boot"
        assert _take(tmp_path / "unmarked", noted=f"operator {OTHER_BOOT}\n") == "unattributed"

    @pytest.mark.parametrize("noted", ["operator\n", "operator \n", f"Operator {BOOT}\n",
                                       f"oper-ator {BOOT}\n", f"\n{BOOT}\n", ""])
    def test_a_note_that_proves_nothing_is_no_cause(self, tmp_path, noted):
        assert _take(tmp_path, noted=noted) == "unattributed"

    @pytest.mark.parametrize("caller", ["", "Watchdog", "two words", "watch-dog", "watchdog\n"])
    def test_a_callers_value_that_is_not_one_lowercase_word_is_no_cause(self, tmp_path, caller):
        assert _take(tmp_path, caller=caller) == "unattributed"

    def test_an_unreadable_boot_id_matches_no_note(self, tmp_path):
        # An empty ID on both sides is not the same boot.
        assert _take(tmp_path, noted="operator \n", boot="") == "unattributed"


class TestWithNoCause:
    def test_a_systemd_retry_is_retry(self, tmp_path):
        assert _take(tmp_path, nrestarts="1") == "retry"
        assert _take(tmp_path, nrestarts="12", spawn=f"{OTHER_BOOT}\n") == "retry"

    def test_a_named_cause_wins_over_a_retry(self, tmp_path):
        assert _take(tmp_path, caller="watchdog", nrestarts="2") == "watchdog"
        assert _take(tmp_path, noted=f"operator {BOOT}\n", nrestarts="2") == "operator"

    @pytest.mark.parametrize("nrestarts", ["0", "", "x"])
    def test_no_restart_counted_is_no_retry(self, tmp_path, nrestarts):
        assert _take(tmp_path, nrestarts=nrestarts) == "unattributed"

    def test_launchd_keeps_no_restart_counter(self, tmp_path):
        assert _take(tmp_path, nrestarts="3", os_name="Darwin") == "unattributed"

    def test_a_start_under_a_new_boot_id_is_boot(self, tmp_path):
        assert _take(tmp_path, spawn=f"{OTHER_BOOT}\n") == "boot"
        assert _take(tmp_path, spawn=f"{OTHER_BOOT}\n", os_name="Darwin") == "boot"

    def test_a_start_under_the_same_boot_id_is_unattributed(self, tmp_path):
        assert _take(tmp_path, spawn=f"{BOOT}\n") == "unattributed"

    @pytest.mark.parametrize("spawn", ["", "\n", None], ids=["touched", "blank", "missing"])
    def test_a_spawn_marker_without_a_boot_id_is_not_a_boot(self, tmp_path, spawn):
        # The first start after this change finds the empty marker older
        # starts touched: that is no evidence of a reboot.
        assert _take(tmp_path, spawn=spawn) == "unattributed"

    def test_an_unreadable_boot_id_claims_no_boot(self, tmp_path):
        assert _take(tmp_path, spawn=f"{OTHER_BOOT}\n", boot="") == "unattributed"


class TestTheBootIdReader:
    @pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
    def test_it_reads_this_hosts_boot_and_the_same_one_twice(self, tmp_path):
        proc = _bash(tmp_path, 'a=$(host_boot_id); b=$(host_boot_id); printf "%s %s" "$a" "$b"',
                     os_name=HOST, boot=None)
        first, second = proc.stdout.split(" ")
        assert first == second
        assert re.fullmatch(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", first), proc.stdout

    def test_an_unsupported_host_has_none(self, tmp_path):
        proc = _bash(tmp_path, "host_boot_id", os_name="SunOS", boot=None)
        assert (proc.returncode, proc.stdout) == (0, "")

    def test_on_macos_it_finds_sysctl_through_sysctl_bin_when_path_has_none(self, tmp_path):
        # A launchd unit's PATH has no /usr/sbin, so a bare sysctl is not found
        # there and every start would read no boot ID. The stubbed door stands
        # in for sysctl_bin's /usr/sbin/sysctl rung, so this runs on Linux too;
        # tests/test_boot_epoch.sh pins that rung under a launchd-shaped PATH.
        no_sysctl = tmp_path / "no-sysctl"
        no_sysctl.mkdir()
        stub = tmp_path / "sysctl"
        stub.write_text('#!/bin/sh\n[ "$1 $2" = "-n kern.bootsessionuuid" ] || exit 1\n'
                        f"printf '%s\\n' {BOOT.upper()}\n")
        stub.chmod(0o755)
        proc = _bash(tmp_path, "sysctl_bin() { printf '%s\\n' \"$STUB\"; }\n"
                     'PATH="$NO_SYSCTL" host_boot_id',
                     os_name="Darwin", boot=None, STUB=stub, NO_SYSCTL=no_sysctl)
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, BOOT.upper(), "")


class TestTheDoorNotesTheCause:
    def test_a_cause_is_noted_with_this_boot(self, tmp_path):
        bot = _bot(tmp_path)
        proc = _bash(tmp_path, 'svc_start_cause_note "$BOT" watchdog', BOT=bot)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert (bot / "data/.start-cause").read_text() == f"watchdog {BOOT}\n"

    def test_no_cause_notes_nothing(self, tmp_path):
        bot = _bot(tmp_path)
        proc = _bash(tmp_path, 'svc_start_cause_note "$BOT" ""', BOT=bot)
        assert (proc.returncode, proc.stderr) == (0, "")
        assert not (bot / "data/.start-cause").exists()

    @pytest.mark.parametrize("cause", ["Watchdog", "two words", "watch-dog"])
    def test_a_bad_cause_is_said_and_not_noted(self, tmp_path, cause):
        bot = _bot(tmp_path)
        proc = _bash(tmp_path, 'svc_start_cause_note "$BOT" "$CAUSE"; printf after', BOT=bot, CAUSE=cause)
        assert proc.returncode == 0 and proc.stdout == "after"
        assert "not one lowercase word" in proc.stderr
        assert not (bot / "data/.start-cause").exists()

    def test_a_failed_note_is_said_and_never_stops_the_start(self, tmp_path):
        bot = tmp_path / "bots" / "worker"
        bot.mkdir(parents=True)
        (bot / "data").write_text("not a directory")
        proc = _bash(tmp_path, 'svc_start_cause_note "$BOT" operator; printf after', BOT=bot)
        assert proc.returncode == 0 and proc.stdout == "after"
        assert "start cause operator not recorded" in proc.stderr

    def test_svc_kick_notes_the_callers_cause_before_it_restarts_the_unit(self, tmp_path):
        bot = _bot(tmp_path)
        units = tmp_path / ".config/systemd/user"
        units.mkdir(parents=True)
        (units / "fixture-worker.service").touch()
        trace = tmp_path / "trace"
        # What the unit's start-bot.sh would read, as it stands when systemctl
        # is asked for the restart.
        script = ('systemctl() { printf "%s|%s\\n" "$*" "$(cat "$BOT/data/.start-cause" 2>/dev/null)" >> "$TRACE"; }\n'
                  'CLAUDLOBBY_START_CAUSE=watchdog svc_kick "$BOT" "" fixture-worker worker >/dev/null\n'
                  'printf "%s" "${CLAUDLOBBY_START_CAUSE-unset}"\n'
                  'rm -f "$BOT/data/.start-cause"\n'
                  'svc_kick "$BOT" "" fixture-worker worker >/dev/null\n')
        proc = _bash(tmp_path, script, BOT=bot, TRACE=trace)
        assert proc.returncode == 0, proc.stderr
        assert trace.read_text().splitlines() == [
            f"--user restart fixture-worker.service|watchdog {BOOT}",
            "--user restart fixture-worker.service|"]
        # The caller's assignment lasted for its call only.
        assert proc.stdout == "unset"

    def _fence(self, tmp_path, *args):
        bot = _bot(tmp_path)
        (bot / "bot.conf").write_text('RC_READY_TIMEOUT_S="1"\nBOT_SERVICE="fixture-worker"\n')
        # As the selected adapter runs it: supervisor.sh alone, whose fence
        # sources the restart policy (and lib-common) for itself.
        proc = subprocess.run(
            ["bash", "-c", '_OS=$(uname -s); . "$1/supervisor.sh"; shift; "$@"', "fence",
             str(LIB), "svc_activation_bot_fence", str(tmp_path), str(bot), *args],
            env=constructed_env(HOME=tmp_path, CLAUDLOBBY_ROOT=tmp_path),
            capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, proc.stderr
        ceiling, token = proc.stdout.strip().split("\t")
        assert token
        return bot, ceiling, proc.stderr

    def test_the_fence_notes_no_cause(self, tmp_path):
        # `bot start` and `bot restart` can still refuse after the fence (the
        # checkpoint and fresh-session checks), so only the call that starts
        # the unit notes a cause.
        bot, ceiling, _ = self._fence(tmp_path, "37")
        assert ceiling == "37"
        assert not (bot / "data/.start-cause").exists()

    @pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
    def test_the_start_takes_what_the_door_noted(self, tmp_path):
        bot = _bot(tmp_path)
        noted = _bash(tmp_path, 'svc_start_cause_note "$BOT" update', BOT=bot, os_name=HOST, boot=None)
        assert noted.returncode == 0, noted.stderr
        taken = _bash(tmp_path, 'start_cause_take "$BOT"', BOT=bot, os_name=HOST, boot=None)
        assert taken.stdout == "update"
        assert not (bot / "data/.start-cause").exists()


# The watchdog still uses svc_kick. Capture the note at its restart call.
KICK = """
systemctl() {
    printf '%s|%s\\n' "$*" "$(cat "$BOT/data/.start-cause" 2>/dev/null)" >> "$TRACE"
    return "$FAIL"
}
CLAUDLOBBY_START_CAUSE=watchdog svc_kick "$BOT" "" fixture-worker worker >/dev/null
"""

# As the native adapter runs a verb (supervision_inventory.Adapter.call):
# supervisor.sh alone, without lib-common.sh, where the boot-ID reader and the
# word check live. The guard proves that nothing here loaded it.
ADAPTER_PRELUDE = """_SUPERVISOR_LIB_DIR="$1"; shift; _OS=$(uname -s) || exit 3
. "$_SUPERVISOR_LIB_DIR/supervisor.sh" || exit 3
if [ -n "${_LIB_COMMON_LOADED:-}" ] || declare -F host_boot_id >/dev/null || declare -F _start_cause_word >/dev/null; then
    exit 9
fi
"""


def _adapter(tmp_path: Path, script: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/bash", "-c", ADAPTER_PRELUDE + script, "adapter", str(LIB)],
                          env=constructed_env(HOME=tmp_path, CLAUDLOBBY_ROOT=tmp_path, **env),
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)


def _kick(tmp_path: Path, *, fail: int, adapter: bool = False,
          **kwargs) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    bot = _bot(tmp_path)
    units = tmp_path / ".config/systemd/user"
    units.mkdir(parents=True)
    (units / "fixture-worker.service").touch()
    trace = tmp_path / "trace"
    env = dict(BOT=bot, TRACE=trace, FAIL=str(fail))
    if adapter:
        # The stubbed systemd paths, on any host; the note still reads this
        # host's own boot ID.
        proc = _adapter(tmp_path, "_OS=Linux\n" + KICK, **env)
    else:
        proc = _bash(tmp_path, KICK, **env, **kwargs)
    return proc, bot, trace.read_text().splitlines()


@pytest.mark.parametrize("fail", [0, 1], ids=["started", "failed"])
def test_svc_kick_notes_its_cause_and_drops_it_if_the_restart_fails(tmp_path, fail):
    proc, bot, calls = _kick(tmp_path, fail=fail)
    assert proc.returncode == fail, proc.stderr
    assert calls == [f"--user restart fixture-worker.service|watchdog {BOOT}"]
    if fail:
        # A start that did not happen leaves no note for a later start in this
        # boot to take as its own.
        assert not (bot / "data/.start-cause").exists()
    else:
        # The unit's start-bot.sh takes it (start_cause_take).
        assert (bot / "data/.start-cause").read_text() == f"watchdog {BOOT}\n"
    assert "start cause" not in proc.stderr


@pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
def test_svc_kick_without_lib_common_preloaded_notes_this_boot(tmp_path):
    boot = _bash(tmp_path, "host_boot_id", os_name=HOST, boot=None).stdout
    assert boot
    proc, bot, calls = _kick(tmp_path, fail=0, adapter=True)
    assert (proc.returncode, proc.stderr) == (0, ""), proc.stderr
    assert calls == [f"--user restart fixture-worker.service|watchdog {boot}"]
    assert (bot / "data/.start-cause").read_text() == f"watchdog {boot}\n"


def test_no_boot_id_is_said_and_the_start_goes_on_without_a_note(tmp_path):
    proc, bot, calls = _kick(tmp_path, fail=0, boot="")
    assert proc.returncode == 0, proc.stderr
    assert calls[-1] == "--user restart fixture-worker.service|"
    assert "start cause watchdog not recorded: no boot ID" in proc.stderr
    assert not (bot / "data/.start-cause").exists()


def test_a_lib_common_that_does_not_load_is_said_and_never_stops_the_start(tmp_path):
    bot = _bot(tmp_path)
    proc = _adapter(tmp_path, '_SUPERVISOR_LIB_DIR="$ELSEWHERE"\n'
                              'svc_start_cause_note "$BOT" operator; printf after',
                    BOT=bot, ELSEWHERE=tmp_path / "elsewhere")
    assert proc.returncode == 0 and proc.stdout == "after", proc.stderr
    assert "start cause operator not recorded: lib-common.sh did not load (rc 3)" in proc.stderr
    assert not (bot / "data/.start-cause").exists()


@pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
@pytest.mark.parametrize("verb,cause", [
    ("bot_enroll", "operator"), ("bot_enroll", ""),
    ("activation_start", "update"), ("activation_resume", "update"),
])
@pytest.mark.parametrize("fail", [0, 1], ids=["started", "failed"])
def test_the_call_that_starts_the_unit_notes_its_cause_and_drops_it_if_that_call_fails(
        tmp_path, monkeypatch, capsys, verb, cause, fail):
    bot = _bot(tmp_path)
    note = bot / "data/.start-cause"
    boot = _bash(tmp_path, "host_boot_id", os_name=HOST, boot=None).stdout
    assert boot
    if HOST == "Linux":
        target = SERVICE[1]
        file = tmp_path / target
        active = SHOWN.replace(SERVICE[0], str(file))
        inactive = active.replace("=active", "=inactive").replace("MainPID=42", "MainPID=0")
        action = "enable" if verb == "bot_enroll" else "start"
        state = {"show": inactive, "daemon-reload": "", "unmask": "", action: "", "after_start": active}
        start = ["systemctl", "--user", action, *(["--now"] if action == "enable" else []), target]
        saved = "enabled loaded active"
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    else:
        target = JOB[1]
        file = tmp_path / "worker.plist"
        action = "bootstrap"
        state = {**GUI, "list": "PID Status Label\n", action: "", "after_bootstrap": GUI["list"]}
        start = ["launchctl", action, target.rsplit("/", 1)[0], str(file)]
        saved = "unchanged loaded active"
        monkeypatch.delenv("SYSCTL_BIN", raising=False)
    file.touch()
    if fail:
        state["fail"] = action
    setup_manager(tmp_path, state)
    monkeypatch.setenv("PATH", str(tmp_path))
    expected = f"{cause} {boot}\n" if cause else None
    calls = []

    def run(argv, **kwargs):
        assert argv[0] in ("systemctl", "launchctl") or argv == ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
        # Resume also checks state after starting. Earlier calls must see no note.
        if argv == start:
            assert (note.read_text() if note.exists() else None) == expected
        elif start not in calls:
            assert not note.exists()
        calls.append(argv)
        return Adapter._run(argv, **kwargs)

    adapter = Adapter(tmp_path, runner=run)
    args = (str(bot), cause) if cause else ()
    if verb == "bot_enroll":
        source = tmp_path / "source" / file.name
        source.parent.mkdir()
        source.touch()
        result = adapter.bot_enroll(source, file, target, *args)
    elif verb == "activation_start":
        result = adapter.activation_start(file, target, *args)
    else:
        result = adapter.activation_resume(file, target, saved, *args)
    assert result.attempted and result.returncode == fail
    assert calls.count(start) == 1
    assert (note.read_text() if note.exists() else None) == (None if fail else expected)
    assert "start cause" not in capsys.readouterr().err


def test_a_user_manager_that_does_not_answer_is_no_script_error(tmp_path):
    """As in a container: the start has no count of retries, and goes on."""
    proc = _bash(tmp_path, 'systemctl() { return 1; }; emit_script_error() { echo "$*" >&2; }; set -euo pipefail\n'
                 'install_error_trap "$BOT"; cause="$(start_cause_take "$BOT")"; echo "$cause"',
                 BOT=_bot(tmp_path), BOT_SERVICE="tmux.worker")
    assert (proc.stdout, proc.stderr) == ("unattributed\n", "")


def _start_slices() -> tuple[str, str]:
    """start-bot.sh's two pieces of this work, as it runs them: taking the
    cause at its top, and from the session spawn through bot_session_started."""
    source = START_BOT.read_text()
    top = source[source.index('_start_cause="$(start_cause_take'):]
    top = top[:top.index("\n", top.index("unset CLAUDLOBBY_START_CAUSE")) + 1]
    spawn = source[source.index('bot_session_spawn "$TMUX_SOCKET"'):]
    emit = spawn.index('emit_fleet_event "bot_session_started"')
    spawn = spawn[:spawn.index("\n", spawn.index('\\"conversation\\"', emit)) + 1]
    return top, spawn


START_PRELUDE = r"""
. "$LIB/lib-common.sh"
set -Eeuo pipefail
trap 'printf "ERR %s\n" "$BASH_COMMAND" >> "$ERRORS"' ERR
_OS=Linux
host_boot_id() { printf '%s' "$FAKE_BOOT"; }
bot_session_spawn() { :; }
emit_fleet_event() { printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$EVENTS"; }
_native_mode="$MODE"
"""


def _start(tmp_path: Path, bot: Path, *, boot: str, mode: str = "resume", **env) -> dict:
    top, spawn = _start_slices()
    events, errors, left = tmp_path / "events", tmp_path / "errors", tmp_path / "left"
    events.unlink(missing_ok=True)
    script = START_PRELUDE + top + 'printf "%s" "${CLAUDLOBBY_START_CAUSE-unset}" > "$LEFT"\n' + spawn
    proc = _bash(tmp_path, script, boot=boot, BOT_DIR=bot, BOT_SERVICE="fixture-worker",
                 TMUX_SOCKET="fixture-worker", TMUX_SESSION="worker", _session_command="claude",
                 MODE=mode, EVENTS=events, ERRORS=errors, LEFT=left, **env)
    assert proc.returncode == 0, proc.stderr
    assert not errors.exists(), errors.read_text()
    # The session never inherits a caller's cause.
    assert left.read_text() == "unset"
    rows = [line.split("\t") for line in events.read_text().splitlines()]
    assert [(kind, source) for kind, source, _ in rows] == [("bot_session_started", "startup")]
    return json.loads(rows[0][2])


def test_each_start_records_its_cause_and_leaves_this_boot_in_the_spawn_marker(tmp_path):
    assert SYSTEM_EVENT_SEVERITY["bot_session_started"] == "notice"
    bot = _bot(tmp_path)
    spawn = bot / "data/.spawn"
    # The first start after this change: the marker an older start touched.
    spawn.touch()
    os.utime(spawn, (1_000_000_000, 1_000_000_000))
    assert _start(tmp_path, bot, boot=BOOT, CLAUDLOBBY_START_CAUSE="watchdog") == {
        "cause": "watchdog", "conversation": "resume"}
    # The marker's time still moves with every start; it now holds the boot.
    assert spawn.stat().st_mtime != 1_000_000_000
    assert spawn.read_text() == f"{BOOT}\n"
    # A start nothing names, in the same boot.
    assert _start(tmp_path, bot, boot=BOOT, mode="fresh") == {
        "cause": "unattributed", "conversation": "fresh"}
    # The first start after a reboot.
    assert _start(tmp_path, bot, boot=OTHER_BOOT) == {"cause": "boot", "conversation": "resume"}
    assert spawn.read_text() == f"{OTHER_BOOT}\n"
    # A start through the unit, whose cause the door noted for this boot.
    (bot / "data/.start-cause").write_text(f"rolling {OTHER_BOOT}\n")
    assert _start(tmp_path, bot, boot=OTHER_BOOT) == {"cause": "rolling", "conversation": "resume"}
    assert not (bot / "data/.start-cause").exists()
    # systemd retrying the start that failed.
    assert _start(tmp_path, bot, boot=OTHER_BOOT, nrestarts="1") == {
        "cause": "retry", "conversation": "resume"}
