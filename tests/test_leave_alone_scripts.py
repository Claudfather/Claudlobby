"""#4075: the scripts leave a bot alone while its note stands, and an alert that it is down says so.

The real keepalive.sh ticks through the rigs of tests/test_keepalive_compact.py and tests/test_signin_restart.py, the
real sweep through that of tests/test_fleet_pulse_stopped.py. No service, session or bot of this computer is touched.
"""
from __future__ import annotations

import json
from pathlib import Path
import platform
import shutil
import subprocess

import pytest

from claudlobby import leave_alone
from tests.conftest import constructed_env
from tests.test_fleet_pulse_stopped import Fleet
from tests.test_keepalive_compact import Rig
from tests.test_signin_restart import SignedOut

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"


def _set(bot_dir):
    return leave_alone.leave(bot_dir, by="operator", reason="a look", seconds=4 * 3600)


def _held(note, why):
    return f"SKIP — bot is left alone until {note.end}, not restarting ({why})"


@pytest.fixture
def signed_out(tmp_path):
    return SignedOut(tmp_path)


def test_keepalive_does_not_bring_back_a_dead_session_before_the_end(signed_out):
    rig = signed_out
    rig.session_gone()
    note = _set(rig.bot)
    rig.tick()
    assert rig.kicks() == [] and _held(note, "session dead") in rig.log()
    leave_alone.end(rig.bot, by="operator")
    rig.tick()
    assert rig.kicks() == ["watchdog"]


def test_a_new_sign_in_waits_for_the_end_and_is_not_counted_as_tried(signed_out):
    rig = signed_out
    note = _set(rig.bot)
    rig.tick()
    assert rig.kicks() == [] and _held(note, "new Claude sign-in") in rig.log()
    assert "the restart waits, because" not in rig.log()  # its reasons are others
    assert not (rig.data / ".signin-restart").exists() and rig.rows("signin_restart_failed") == []
    leave_alone.end(rig.bot, by="operator")
    rig.tick()
    assert rig.kicks() == ["watchdog"]


def test_a_dead_connection_waits_for_the_end_and_no_attempt_is_counted(signed_out):
    rig = signed_out
    (rig.data / ".signed-out").unlink()
    rig.saved(ago=7200)
    rig.show("idle-before-turn")
    rig.conf["OBSERVABILITY_BRIDGE_HEAL"] = "1"
    with open(rig.lib / "lib-common.sh", "a") as stream:
        stream.write("bridge_down_state() { echo no_bridge; }\n")
    note = _set(rig.bot)
    rig.tick()
    assert rig.kicks() == [] and _held(note, "bridge poller dark") in rig.log()
    assert not (rig.data / ".bridge-heal").exists() and rig.rows("bridge_heal") == []
    leave_alone.end(rig.bot, by="operator")
    rig.tick()
    assert rig.kicks() == ["watchdog"] and (rig.data / ".bridge-heal").read_text() == "1"


def test_a_reload_waits_for_the_end(tmp_path):
    rig = Rig(tmp_path)
    (rig.data / ".reload-pending").touch()
    rig.show("idle-before-turn", on_submit="idle-before-turn")
    _set(rig.bot)
    rig.tick()
    assert rig.keys() == [] and (rig.data / ".reload-pending").exists()
    leave_alone.end(rig.bot, by="operator")
    rig.tick()
    assert rig.keys()[:1] == ["TEXT /reload-plugins"] and not (rig.data / ".reload-pending").exists()


def _ended_by(rig, note):
    """The one row of the request that the note ended; nothing of it waits any more."""
    (row,) = rig.rows("compaction_skipped")
    assert {key: row["data"][key] for key in ("request_id", "by", "reason", "request", "until")} == {
        "request_id": "req-1", "by": "bot:kfleet/b1", "reason": "left_alone", "request": "dropped", "until": note.end}
    assert not rig.pending()


def test_a_compaction_that_waits_is_ended_at_the_next_look_and_not_made_up_later(tmp_path):
    rig = Rig(tmp_path)
    rig.request()
    note = _set(rig.bot)
    (rig.data / ".turn-open").touch()
    rig.tick()
    _ended_by(rig, note)
    assert f"request req-1 dropped unsent: bot is left alone until {note.end}" in rig.compact_log()[-1]
    leave_alone.end(rig.bot, by="operator")
    (rig.data / ".turn-open").unlink()
    rig.tick()
    assert rig.keys() == [] and len(rig.rows()) == 1


def test_a_bot_that_asked_with_carry_on_is_told_that_it_was_not_compacted_and_goes_on(tmp_path):
    rig = Rig(tmp_path)
    rig.request(carry_on=True)
    note = _set(rig.bot)
    (rig.data / ".turn-open").touch()
    rig.show("running-turn")
    rig.tick()
    assert rig.keys() == [] and rig.rows() == [] and rig.pending()  # its turn goes on, so it needs no line yet
    (rig.data / ".turn-open").unlink()
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    _ended_by(rig, note)
    line = f"Your compaction was not done: you are left alone until {note.end}. Carry on with your open work."
    assert rig.keys() == [f"TEXT {line}", "KEY Enter"]
    (sent,) = rig.rows("compaction_carry_on_sent")
    assert sent["data"]["request_id"] == "req-1"
    leave_alone.end(rig.bot, by="operator")
    rig.show("idle-before-turn")
    rig.tick()
    assert rig.keys() == [f"TEXT {line}", "KEY Enter"] and len(rig.rows()) == 2


def test_a_note_that_is_over_before_the_turn_leaves_the_compaction_to_be_done(tmp_path):
    rig = Rig(tmp_path)
    rig.request(carry_on=True)
    _set(rig.bot)
    (rig.data / ".turn-open").touch()
    rig.tick()
    leave_alone.end(rig.bot, by="operator")
    (rig.data / ".turn-open").unlink()
    rig.show("idle-before-turn", on_submit="idle-before-turn")
    rig.tick()
    assert rig.keys() == ["TEXT /compact", "KEY Enter"] and rig.rows("compaction_skipped") == []
    assert rig.rows("script_error") == []  # a "no" that it expects is no error, in a Mac's bash 3.2 either


def test_the_line_to_a_bot_that_was_not_compacted_waits_for_a_ready_pane(tmp_path):
    rig = Rig(tmp_path)
    rig.request(carry_on=True)
    note = _set(rig.bot)
    rig.show("held-box")
    rig.tick()
    _ended_by(rig, note)
    assert rig.keys() == []
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert rig.keys()[0].startswith(f"TEXT Your compaction was not done: you are left alone until {note.end}.")


def test_nothing_but_a_time_is_typed_from_the_note_of_the_line(tmp_path):
    rig = Rig(tmp_path)
    (rig.data / ".compact-carry-on").write_text(f"{rig.now}\t{rig.now}\treq-1\tbot:kfleet/b1\t-\t/clear\n")
    rig.tick()
    (row,) = rig.rows()
    assert row["type"] == "compaction_carry_on_failed" and row["data"]["reason"] == "note_unreadable"
    assert rig.keys() == [] and not (rig.data / ".compact-carry-on").exists()


def _team(tmp_path):
    """A team of two workers and its lead, whose service files are there and whose commands are written down."""
    fleet = tmp_path / "local/acme"
    for bot in ("alex", "blake", "ari"):
        folder = fleet / "runtime/bots" / bot
        (folder / "data").mkdir(parents=True)
        (folder / "bot.conf").write_text(f"BOT_ID={bot}\nBOT_SERVICE=com.acme.{bot}\nMANAGER_TMUX=ari\n")
    (fleet / "fleet.yaml").write_text("fleet:\n  name: acme\n  bots:\n" + "".join(
        f"    {bot}:\n      expertise: [software-engineering]\n" for bot in ("alex", "blake", "ari")))
    (tmp_path / "state").mkdir()
    (tmp_path / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True,
        "projects": {str(bot.resolve()): {"hasTrustDialogAccepted": True} for bot in (fleet / "runtime/bots").iterdir()},
    }))
    return fleet / "runtime/bots"


# What the scripts reach beyond themselves. ON_RESTART runs before a restart answers, which is refused for ``alex``.
STAND_INS = r'''
svc_is_registered() { return 0; }
emit_failure_alert() { echo "ALERT $2: $3 | ${*:4}" >> "$CALLS"; }
claudlobby_cli() {
    echo "$*" >> "$CALLS"
    case "$*" in *"bot restart alex "*) eval "${ON_RESTART:-}"; return 4 ;; esac
}
'''


def _restarts(tmp_path, script, **env):
    """The script's own sweep over the team. Returns its run, its log and what it called."""
    calls, log, lib = tmp_path / "calls", tmp_path / "state" / script.replace(".sh", ".log"), tmp_path / "lib"
    lib.mkdir()
    shutil.copy(LIB / script, lib)
    shutil.copy(LIB.parent / "first_use.py", tmp_path)
    (lib / "lib-common.sh").write_text(f'. "{LIB}/lib-common.sh"\n{STAND_INS}')
    argv = [str(lib / script), "acme"] if script.startswith("weekly") else [
        "-c", f'. "{lib / script}"; LOG="{log}"; WORKERS_ONLY=1; MANAGERS_ONLY=0; SKIP_HEALTHY=0; CONTINUE_ON_FAIL=1; '
        'rr_roster() { printf "generation\\nacme\\t%s/local/acme/runtime/bots\\talex ari blake\\n" "$CLAUDLOBBY_ROOT"; }; '
        'rr_current() { return 0; }; '
        'CEILING=1; CEILING_SET=1; RESTARTED=0; SKIPPED=0; FAILED=0; rr_process_fleet acme; '
        'echo "restarted=$RESTARTED skipped=$SKIPPED failed=$FAILED"']
    done = subprocess.run(["/bin/bash", *argv], capture_output=True, text=True, timeout=60, env=constructed_env(
        CLAUDLOBBY_ROOT=tmp_path, HOME=tmp_path, CALLS=calls, **env))
    return done, log.read_text(), calls.read_text()


@pytest.mark.parametrize("script, event", [
    ("weekly-worker-restart.sh", "restart_failed"), ("rolling-restart.sh", "rolling_restart_stalled")])
def test_the_alert_of_a_restart_that_failed_is_raised_with_the_bots_name(tmp_path, script, event):
    _team(tmp_path)
    [alert] = [row for row in _restarts(tmp_path, script)[2].splitlines() if row.startswith("ALERT")]
    assert alert.startswith(f"ALERT {event}: ") and alert.endswith(" | alex")


@pytest.mark.parametrize("when", ["before the sweep", "while the bot waits to restart"])
@pytest.mark.parametrize("script, line", [
    ("weekly-worker-restart.sh", "RESTART skip (left alone until {end}): alex"),
    ("rolling-restart.sh", "SKIP (left alone until {end}): alex")])
def test_the_weekly_and_the_rolling_restart_leave_the_bot_out_without_an_alert(tmp_path, script, line, when):
    bots = _team(tmp_path)
    note, kept = _set(bots / "alex"), tmp_path / "kept"
    set_later = ""
    if when != "before the sweep":
        (bots / "alex/data/.leave-alone").rename(kept)
        set_later = f'mv "{kept}" "{bots}/alex/data/.leave-alone"'
    done, said, calls = _restarts(tmp_path, script, ON_RESTART=set_later)
    assert done.returncode == 0, done.stderr
    assert line.format(end=note.end) in said and "alex" not in "".join(
        row for row in calls.splitlines(True) if row.startswith("ALERT"))
    assert ("bot restart alex " in calls) is bool(set_later) and "bot restart blake " in calls
    counted = done.stdout if script.startswith("rolling") else said
    assert ("restarted=1 skipped=2 failed=0" if script.startswith("rolling") else
            "1 restarted, 2 manager(s) skipped, 0 failed") in counted


@pytest.mark.skipif(platform.system() != "Linux", reason="drives the systemd branch")
@pytest.mark.skipif(shutil.which("tmux") is None, reason="fleet-pulse needs tmux")
@pytest.mark.parametrize("unit, said", [
    ("active", "session_missing — tmux session 'm' is gone"),
    ("failed", "service_down — unit 'com.t.m' state=failed; tmux session 'm' is gone")])
def test_an_alert_that_the_bot_is_down_says_that_it_is_left_alone(tmp_path, unit, said, *, scratch_plane_env):
    fleet = Fleet(tmp_path)
    folder = fleet.bot("m", unit=unit)
    with open(folder / "bot.conf", "a") as conf:  # the lead: what is wrong with it goes to the team's chat
        conf.write("MANAGER_TMUX=m\n")
    note = _set(folder)
    fleet.sweep(scratch_plane_env)
    posts = fleet.capture.read_text().splitlines()
    assert [line for line in posts if said in line] == [
        f"FLEET ALERT (f manager): m {said}; the bot is left alone until {note.end}, so keepalive does not restart it "
        "before then"]
    assert "a look" not in fleet.capture.read_text()


def test_the_look_starts_no_program_while_there_is_no_note(tmp_path):
    """Keepalive looks at every tick."""
    (tmp_path / "data").mkdir()
    done = subprocess.run(
        ["/bin/bash", "-c", f'. "{LIB}/lib-common.sh"; PATH=/nowhere; bot_left_alone "$1" || echo "rc $?"', "_",
         str(tmp_path)], capture_output=True, text=True, timeout=30, env=constructed_env(HOME=tmp_path))
    assert (done.stdout, done.stderr) == ("rc 1\n", "")
