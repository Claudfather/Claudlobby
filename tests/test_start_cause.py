"""Every start records its cause.

start-bot.sh records one `bot_session_started` per session it starts, with
`cause` and `conversation` (`resume` or `fresh`). A unit runs start-bot.sh with
its own fixed environment, so the CLAUDLOBBY_START_CAUSE of whoever asked for
the start never reaches it that way: the supervisor door that starts the unit
writes the cause, with this boot's ID, into data/.start-cause
(svc_start_cause_note), and start-bot.sh takes it from there
(start_cause_take). With no cause, a systemd retry records `retry`, a start
under a new boot ID records `boot`, and any other start `unattributed`.

Boot IDs come from `host_boot_id`, the one reader; it is stubbed here except
where the real reader is the subject. NRestarts comes from a `systemctl` stub
on PATH. Each caller's cause is pinned where that caller is driven: keepalive
in tests/test_supervisor_lifecycle.sh, the rolling and weekly restarts in
tests/test_rolling_restart.sh, `bot start` and `bot restart` in
tests/test_bot_operations.py, and the host update's restore in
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
from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby" / "_runtime_scripts"
START_BOT = LIB / "start-bot.sh"
BOOT = "0b6d9245-3414-4048-a8cc-7a0c32ef31b8"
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

    @pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
    def test_the_fence_notes_the_cause_it_is_given(self, tmp_path):
        boot = _bash(tmp_path, "host_boot_id", os_name=HOST, boot=None).stdout
        bot, ceiling, _ = self._fence(tmp_path, "", "operator")
        assert ceiling == "121"  # an empty ceiling keeps the bot's own
        assert (bot / "data/.start-cause").read_text() == f"operator {boot}\n"

    def test_the_fence_with_no_cause_notes_nothing(self, tmp_path):
        bot, ceiling, _ = self._fence(tmp_path, "37")
        assert ceiling == "37"
        assert not (bot / "data/.start-cause").exists()

    def test_the_fence_still_fences_on_a_bad_cause(self, tmp_path):
        bot, _, stderr = self._fence(tmp_path, "", "Operator")
        assert "not one lowercase word" in stderr
        assert not (bot / "data/.start-cause").exists()

    @pytest.mark.skipif(HOST not in ("Linux", "Darwin"), reason="a supported host")
    def test_the_start_takes_what_the_door_noted(self, tmp_path):
        bot = _bot(tmp_path)
        noted = _bash(tmp_path, 'svc_start_cause_note "$BOT" update', BOT=bot, os_name=HOST, boot=None)
        assert noted.returncode == 0, noted.stderr
        taken = _bash(tmp_path, 'start_cause_take "$BOT"', BOT=bot, os_name=HOST, boot=None)
        assert taken.stdout == "update"
        assert not (bot / "data/.start-cause").exists()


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
                 TMUX_SOCKET="fixture-worker", TMUX_SESSION="worker", CLAUDE_CMD="claude",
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
