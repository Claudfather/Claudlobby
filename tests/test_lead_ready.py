"""A person can write to a new team once its lead is up, while its other bots still start.

Four parts, each over the fixture of the code it tests:

- the proof, ``git_update.lead_proven``: a function of the update's record alone;
- the cue, ``lead_ready``, that the restore writes: over tests/test_update_operation.py's stand-in store;
- the waiter's one early pass and its end before the finish: the real stable launcher of
  tests/test_package_resources.py, with a stand-in for the updater's status and for the application;
- the early pass and the finish that follows it: tests/test_team_start.py's started computer. The updater's job
  runs in this process, and the early pass is called from inside it, at the turn of the first bot after the lead.
"""

from __future__ import annotations

from copy import deepcopy
import fcntl
import itertools
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from claudlobby import git_update as updater
from claudlobby import update_operation as operation
from claudlobby.command_result import CommandFailure
from claudlobby.commands import host_owner_setup as guide
from claudlobby.git_update import UpdateError, read_update
from claudlobby.plane import team_start
from tests import test_team_run as team_run
from tests.conftest import constructed_env
from tests.test_package_resources import _SETUP_BINDING, _run, _setup_status_entry, _stable_launcher
from tests.test_plane_owner_setup import (  # noqa: F401  (fixtures, and the helpers they come with)
    ACTOR_UID, ALIAS, FLEET_UID, FakeCard, _unattended, marked_setup, message_grants, preview_payload, setup_authority,
    team_setup)
from tests.test_team_start import Started, _bots_that_stay_down, _edit_row, _saved, _sent_once
from tests.test_update_operation import Store, _scope, record as plain_record

TEAM = "web-app"
LEAD, ENGINEER = f"{TEAM}-lead.service", f"{TEAM}-engineer.service"
#: What a bot's row holds once this update has started it and seen it ready.
READY = {"restore": "done", "readiness": {"ceiling": 30, "token": "the mark of this start"}}


def _bot(name, **progress):
    """One bot of the new team on the record: its unit, its folder and its terminal's socket."""
    return {"intent": {"target": f"{TEAM}-{name}.service", "manager": "Linux", "scheduled": False, "phase": "bots",
                       "installed": [], "kind": "added", "disposition": "running",
                       "bot_binding": [f"/data/bots/{name}", f"{TEAM}-{name}", "/tmp/private"],
                       "declaration": {"fleet": TEAM, "bot": name}}, **progress}


# --- The proof: the record's own rows say that this update brought the lead up ---------------------------------------


def _restoring():
    """An addition's record while it restores: the lead is up by this update's own start, another bot is on its way."""
    return {"phase": "restore", "maintenance": False, "config_committed": True, "health_errors": {},
            "consumers": {LEAD: _bot("lead", **deepcopy(READY)),
                          ENGINEER: _bot("engineer", restore="pending", readiness={"ceiling": 30, "token": "its own mark"}),
                          "recorder.service": {"intent": {"target": "recorder.service", "bot_binding": None},
                                               "restore": "done"}}}


def test_the_record_proves_a_lead_that_this_update_started_and_saw_ready():
    """Guards `git_update.lead_proven` and `lead_unit`: the proof holds while other bots still come up, and once all
    is done."""
    record = _restoring()
    assert updater.lead_unit(record, TEAM, "lead") == LEAD
    assert updater.lead_proven(record, TEAM, "lead") is True and not updater.healthy_done(record)
    assert updater.lead_proven({**record, "phase": "done"}, TEAM, "lead") is True


NOT_PROVEN = {
    "the update has not committed yet": lambda record: record.update(phase="commit"),
    "it is in maintenance": lambda record: record.update(maintenance=True),
    "nothing says that maintenance is over": lambda record: record.pop("maintenance"),
    "the configuration is not committed": lambda record: record.update(config_committed=False),
    "a stage failed": lambda record: record.update(stage_error={"stage": "restore", "detail": "synthetic"}),
    "the update ended with something down": lambda record: record.update(phase="done", health_errors={"a": "b"}),
    "another bot failed to come back": lambda record: record["consumers"][ENGINEER].update(restore_error="not ready"),
    "a service failed to come back": lambda record: record["consumers"]["recorder.service"].update(restore_error="down"),
    "the lead is only on its way": lambda record: record["consumers"][LEAD].update(restore="pending"),
    "the lead failed to come back": lambda record: record["consumers"][LEAD].update(restore_error="not ready"),
    "somebody else started the lead": lambda record: record["consumers"][LEAD].update(outcome="started again since"),
    "the lead was left out": lambda record: record["consumers"][LEAD].update(outcome="left uninstalled"),
    "a stop was asked for": lambda record: record["consumers"][LEAD].update(stop_asked=True),
    "the lead answered no mark of this update": lambda record: record["consumers"][LEAD].update(readiness=None),
    "its mark has no token": lambda record: record["consumers"][LEAD]["readiness"].update(token=""),
    "the lead was not to run": lambda record: record["consumers"][LEAD]["intent"].update(disposition="stopped"),
    "the row is another team's": lambda record: record["consumers"][LEAD]["intent"]["declaration"].update(fleet="other"),
    "two rows claim to be the lead": lambda record: record["consumers"].update(again=_bot("lead", **deepcopy(READY))),
    "a row is not a row": lambda record: record["consumers"].update(broken="not a row"),
    "the record has no rows": lambda record: record.pop("consumers"),
}


@pytest.mark.parametrize("why", NOT_PROVEN)
def test_the_record_proves_no_lead_when(why):
    """Guards each condition of `git_update.lead_proven`: one that fails is enough."""
    record = _restoring()
    NOT_PROVEN[why](record)
    assert updater.lead_proven(record, TEAM, "lead") is False


@pytest.mark.parametrize("team, manager", [("another-team", "lead"), (TEAM, "reviewer"), (TEAM, "engineer"),
                                           (TEAM, None), (TEAM, "")])
def test_only_the_named_lead_of_the_named_team_counts(team, manager):
    """Guards `git_update.lead_unit`: another team, a bot that is not on the record, one that is not up, and no name."""
    assert updater.lead_unit(_restoring(), team, manager) is None
    assert updater.lead_proven(_restoring(), team, manager) is False
    assert updater.lead_proven(None, TEAM, "lead") is False


# --- The cue: what the restore writes into the record ---------------------------------------------------------------


def _addition(*names):
    """An addition's record as its restore begins, for the stand-in store: committed, with the new team's bots."""
    data = plain_record()
    del data["consumers"]["bot"]
    data["consumers"].update({f"{TEAM}-{name}.service": _bot(name) for name in names})
    manifest = f"/data/local/{TEAM}/fleet.yaml"
    data.update(phase="restore", maintenance=False, config_committed=True, scope=_scope(data["consumers"]),
                addition_scope={"manifests": {manifest: "a" * 64}},
                candidate_config={"fingerprint": "candidate", "fleets": {TEAM: {"manifest": manifest}},
                                  "identities": {"fleets": {TEAM: {"manager": "lead"}}}})
    return data


def _restore(monkeypatch, data, *, starting=(), prompt_in_at=None, failing=(), leaves=None):
    """Run the restore over the stand-in store. Each bot's start is asked for first, and its turn sees it ready, as the
    service manager would answer. ``starting``: the (socket, session) of each start whose own first prompt is not in,
    until the turn of ``prompt_in_at``. ``failing``: the units that do not come up. ``leaves``: what else a unit's
    turn leaves on its row. Returns the store, the turns in order, what was asked about a start, and the record."""
    store, turns, asked = Store(data), [], []
    still = set(starting)
    ticks = itertools.count(1000)
    monkeypatch.setattr(operation, "read_current_config", lambda *_args, **_kwargs: data["candidate_config"])
    monkeypatch.setattr(operation, "_resume_restarted", lambda *_args: None)
    monkeypatch.setattr(operation, "_record_changed_teams", lambda *_args: None)
    monkeypatch.setattr(operation, "ask_again", lambda *_args: None)  # the service manager is not asked here
    monkeypatch.setattr(operation, "_epoch", lambda: next(ticks))

    def still_starting(root, socket, session):
        asked.append((root, socket, session))
        return (socket, session) in still
    monkeypatch.setattr(operation, "still_starting", still_starting)

    def restore(store, key, _adapter, _current, ask=False):
        if not ask:
            turns.append(key)
            if key == prompt_in_at:
                still.clear()
            if key in failing:
                raise UpdateError("it did not report ready after its start")
        current = store.load()
        row = current["consumers"][key]
        if row["intent"]["bot_binding"]:
            row.setdefault("readiness", {"ceiling": 30, "token": "the mark of " + key})
        row["restore"] = "pending" if ask else "done"
        if not ask:
            row.update((leaves or {}).get(key, {}))
        store.save(current)
    monkeypatch.setattr(operation, "restore_consumer", restore)
    return store, turns, asked, operation.restore_operation(store, None)


def _bots(saved):
    """How far each bot is on a saved record."""
    return {key: row.get("restore") for key, row in saved["consumers"].items() if row["intent"]["bot_binding"]}


def test_the_restore_writes_the_cue_once_when_the_lead_is_up_and_the_others_are_not(monkeypatch):
    """Guards `update_operation._note_lead_ready` and its place in `restore_operation`: the cue comes right after the
    lead's turn, names its unit and a time, and no later save changes it."""
    store, turns, asked, result = _restore(monkeypatch, _addition("lead", "reviewer", "tester"))
    reviewer, tester = f"{TEAM}-reviewer.service", f"{TEAM}-tester.service"
    assert turns[-4:] == [LEAD, reviewer, tester, "timer"]
    cue = result["lead_ready"]
    assert set(cue) == {TEAM} and cue[TEAM]["unit"] == LEAD and type(cue[TEAM]["at"]) is int
    first = next(index for index, saved in enumerate(store.history) if "lead_ready" in saved)
    assert _bots(store.history[first]) == {LEAD: "done", reviewer: "pending", tester: "pending"}
    assert all(saved["lead_ready"] == cue for saved in store.history[first:]), "written once, with one time"
    assert asked == [(Path("/data"), f"{TEAM}-lead", "lead")], "the mark is named by the lead's socket and session"
    assert result["phase"] == "done" and result["health_errors"] == {}


def test_the_cue_waits_for_the_lead_s_own_first_prompt_and_nothing_waits_for_the_cue(monkeypatch):
    """Guards the look at `turn_marks.still_starting` in `_note_lead_ready`: while the lead's start still has its own
    prompt to type there is no cue, the turn of each later bot looks again, and the restore never waits."""
    lead = (f"{TEAM}-lead", "lead")
    reviewer, tester = f"{TEAM}-reviewer.service", f"{TEAM}-tester.service"
    store, _turns, _asked, result = _restore(monkeypatch, _addition("lead", "reviewer", "tester"), starting=[lead],
                                             prompt_in_at=reviewer)
    first = next(saved for saved in store.history if "lead_ready" in saved)
    assert _bots(first) == {LEAD: "done", reviewer: "done", tester: "pending"}
    assert result["lead_ready"][TEAM]["unit"] == LEAD

    store, turns, asked, result = _restore(monkeypatch, _addition("lead", "reviewer", "tester"), starting=[lead])
    assert "lead_ready" not in result and not any("lead_ready" in saved for saved in store.history)
    assert len(asked) == 3, "after each later bot's turn, and once after the last"
    assert turns[-4:] == [LEAD, reviewer, tester, "timer"] and result["phase"] == "done" and result["health_errors"] == {}


@pytest.mark.parametrize("how", ["somebody else started it", "it answered no mark of this update", "it was left out",
                                 "it did not come up", "another bot failed before it", "a bot is added, not a team",
                                 "the team is not the one added", "no team is added"])
def test_the_cue_is_only_for_a_new_team_s_lead_that_this_update_saw_ready(monkeypatch, how):
    """Guards the conditions of the cue (`_new_leads`, `lead_proven`): no cue for any other update, team or lead."""
    data = _addition("engineer", "lead") if how == "another bot failed before it" else _addition("lead", "reviewer")
    options = {}
    if how == "somebody else started it":
        options["leaves"] = {LEAD: {"outcome": "started again since", "readiness": None}}
    elif how == "it answered no mark of this update":
        options["leaves"] = {LEAD: {"readiness": None}}
    elif how == "it was left out":
        options["leaves"] = {LEAD: {"outcome": "left uninstalled"}}
    elif how == "it did not come up":
        options["failing"] = [LEAD]
    elif how == "another bot failed before it":
        options["failing"] = [ENGINEER]
    elif how == "a bot is added, not a team":
        data["addition_scope"] = {"bot": {"fleet": TEAM, "name": "reviewer"}}
    elif how == "the team is not the one added":
        data["addition_scope"] = {"manifests": {"/data/local/another-team/fleet.yaml": "a" * 64}}
    else:
        del data["addition_scope"]
    store, _turns, _asked, result = _restore(monkeypatch, data, **options)
    assert "lead_ready" not in result and not any("lead_ready" in saved for saved in store.history)
    assert result["phase"] == "done"


def test_an_update_that_goes_on_writes_the_cue_for_a_lead_that_was_up_already_and_never_again(monkeypatch):
    """Guards the stage's recovery: `host update continue` enters the restore again, finds the lead done, writes the
    cue that the earlier run did not get to, and leaves a cue that is there as it is."""
    reviewer = f"{TEAM}-reviewer.service"
    data = _addition("lead", "reviewer")
    data["consumers"][LEAD].update(deepcopy(READY))
    store, turns, _asked, result = _restore(monkeypatch, data)
    assert LEAD not in turns, "a bot that is up is not started again"
    first = next(saved for saved in store.history if "lead_ready" in saved)
    assert _bots(first) == {LEAD: "done", reviewer: "pending"} and result["lead_ready"][TEAM]["unit"] == LEAD

    kept = {TEAM: {"unit": LEAD, "at": 5}}
    data = _addition("lead", "reviewer")
    data["consumers"][LEAD].update(deepcopy(READY))
    data["consumers"][reviewer].update(restore="pending", restore_error="it did not report ready",
                                       readiness={"ceiling": 30, "token": "an earlier mark"})
    data["lead_ready"] = deepcopy(kept)
    store, turns, asked, result = _restore(monkeypatch, data)
    assert reviewer in turns and result["health_errors"] == {}
    assert result["lead_ready"] == kept and all(saved["lead_ready"] == kept for saved in store.history) and asked == []


def test_a_cue_that_cannot_be_written_ends_nothing(monkeypatch, capsys):
    """Guards the `except` of `_note_lead_ready`: nothing of the update depends on the cue."""
    def broken(*_args):
        raise OSError("synthetic")
    monkeypatch.setattr(operation, "lead_unit", broken)
    store, turns, _asked, result = _restore(monkeypatch, _addition("lead", "reviewer"))
    assert result["phase"] == "done" and result["health_errors"] == {} and "lead_ready" not in result
    assert turns[-3:] == [LEAD, f"{TEAM}-reviewer.service", "timer"]
    assert "the cue that a new team's lead is ready was not written (OSError)" in capsys.readouterr().err


# --- The waiter: one early pass on the cue, and gone before the finish -----------------------------------------------

#: The updater's status, as the waiter reads it: what the test last put into status.json, and one line for each read.
_STATUS = """import json, os, sys
from pathlib import Path
root = Path(sys.argv[sys.argv.index('--root') + 1])
assert sys.argv[-5:] == ['host', 'update', 'status', '--full', '--json']
with (root / 'status-reads').open('a') as reads:
    reads.write(str(os.getpid()) + '\\n')
print(json.dumps({'read_only': True, 'update': json.loads((root / 'status.json').read_text())}))
"""

#: The application, as both passes reach it: one line for each run, with what it was started with and what it holds.
#: An early pass then ends, fails, stays, or stays and ignores SIGTERM, as the file early-mode says. One that stays
#: ends by itself after two minutes, so a test that fails leaves nothing running for long.
_MAIN = """import json, os, signal, stat, sys, time
from pathlib import Path


def _null(fd):
    found = os.fstat(fd)
    return stat.S_ISCHR(found.st_mode) and found.st_rdev == os.stat(os.devnull).st_rdev


def _holds(fd, path):
    try:
        return os.fstat(fd).st_ino == os.stat(path).st_ino
    except OSError:
        return False


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def main(argv):
    root = Path(os.environ['CLAUDLOBBY_ROOT'])
    early = '--_finish-early' in argv
    mode = (root / 'early-mode').read_text() if early else ''
    if mode == 'deaf':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    runs = root / 'runs'
    earlier = [json.loads(line) for line in runs.read_text().splitlines()] if runs.exists() else []
    line = {'early': early, 'argv': argv, 'pid': os.getpid(), 'earlier_gone': [_gone(run['pid']) for run in earlier],
            'holds_liveness': _holds(int(os.environ['LIVENESS_FD']), root / 'alive'),
            'streams_null': [_null(1), _null(2)]}
    with runs.open('a') as stream:
        stream.write(json.dumps(line) + '\\n')
    ends = time.monotonic() + 120  # by itself in the end, whatever becomes of the test
    while mode in ('stays', 'deaf') and time.monotonic() < ends:
        time.sleep(0.05)
    if not early:
        print(json.dumps(line))
    if mode in ('ends', 'fails'):
        (root / 'early-over').write_text('it ends now')  # its last act: what follows is only the way out
    return 6 if mode == 'fails' else 0
"""
_FINISH = ["host", "owner", "setup", "--_finish-setup", *_SETUP_BINDING]
_CUE = {TEAM: {"unit": LEAD, "at": 1800000000}}


def _status(root, **changes):
    """Put the update's record, as the waiter will read it next, in place: an addition that restores."""
    record = {"schema": 1, "request_id": _SETUP_BINDING[1], "target": _SETUP_BINDING[3],
              "config_fingerprint": _SETUP_BINDING[2], "phase": "restore", "maintenance": False, "config_committed": True,
              "health_errors": {}, "addition_scope": {"manifests": {f"/data/local/{TEAM}/fleet.yaml": "c" * 64}}, **changes}
    temporary = root / "next-status"
    temporary.write_text(json.dumps(record))
    temporary.replace(root / "status.json")


def _until_file(path, condition=bool, seconds=40):
    """Wait until the waiter's stand-ins have written ``path`` as far as ``condition`` asks. Longer than
    tests/test_package_resources.py's wait: each step here is a new Python or two, on a computer that may be busy."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and condition(path.read_text()):
            return
        time.sleep(0.02)
    pytest.fail(f"the waiter's stand-ins did not get as far as {path.name} within {seconds} s")


def _read_again(root, more=2):
    """Wait until the waiter has read the status ``more`` times from now on: it has acted on what is there."""
    reads = root / "status-reads"
    count = len(reads.read_text().splitlines()) if reads.exists() else 0
    _until_file(reads, lambda text: len(text.splitlines()) >= count + more)


def _runs(root):
    return [json.loads(line) for line in (root / "runs").read_text().splitlines()]


@pytest.fixture
def waiting(tmp_path):
    """A stable launcher whose waiter can be started: ``start(mode)`` starts it with one more open file, as the team
    start hands the waiter its liveness lock, and returns its process. The test ends whatever is left."""
    installation = _stable_launcher(tmp_path)
    _run([sys.executable, "-m", "venv", "--without-pip", installation.environment], tmp_path)
    root = installation.data_root
    _setup_status_entry(installation, _STATUS)
    (installation.source / "claudlobby/__main__.py").write_text(_MAIN)
    (root / "alive").write_text("")
    started, held = [], []

    def start(mode):
        (root / "early-mode").write_text(mode)
        low = os.open(root / "alive", os.O_RDWR)
        held.append(fcntl.fcntl(low, fcntl.F_DUPFD, 100))  # a number that nothing in the child takes by chance
        os.close(low)
        started.append(subprocess.Popen(
            [str(installation.cli), "--root", str(root), "_setup-wait", *_SETUP_BINDING], cwd=root,
            env=constructed_env(LIVENESS_FD=held[-1]), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            pass_fds=(held[-1],)))
        return started[-1]
    yield installation, root, start
    for process in started:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    for fd in held:
        os.close(fd)


@pytest.mark.parametrize("early", ["ends", "fails", "stays", "deaf"])
def test_the_waiter_runs_one_early_pass_on_the_cue_and_is_alone_before_the_finish(waiting, early):
    """Guards `installation._setup_wait`, `_lead_cue`, `_early_finish` and `_end_early_finish`: no early pass without
    the cue; one on the cue, however often it is read; whatever the early pass does (end, fail, stay, ignore
    SIGTERM), it is gone before the finish starts, and the finish is started as ever. The early pass holds neither
    the waiter's other open file nor its output."""
    installation, root, start = waiting
    _status(root)
    process = start(early)
    _read_again(root)
    assert not (root / "runs").exists(), "a record without the cue started an early pass"
    _status(root, lead_ready=_CUE)
    _until_file(root / "runs")
    if early in ("ends", "fails"):
        # It has to be over by itself before the waiter reads that the update is done, or the waiter ends it.
        _until_file(root / "early-over")
    _read_again(root)
    _status(root, phase="done", lead_ready=_CUE)
    output, errors = process.communicate(timeout=60)
    assert process.returncode == 0, errors
    first, last = _runs(root)
    finish = ["--root", str(root), *_FINISH]
    assert (first["early"], first["argv"]) == (True, [*finish, "--_finish-early"])
    assert (last["early"], last["argv"]) == (False, finish) and json.loads(output) == last
    assert first["pid"] != process.pid == last["pid"], "the finish takes the waiter's place, the early pass is its child"
    assert last["earlier_gone"] == [True], "the early pass was still there when the finish started"
    # How it went is one line in the waiter's log: ended by itself, asked to stop (-15), or ended (-9).
    ended = {"ends": 0, "fails": 6, "stays": -signal.SIGTERM, "deaf": -signal.SIGKILL}[early]
    assert f"setup_finish early_pass exit={ended}\n" in errors
    assert first["holds_liveness"] is False and first["streams_null"] == [True, True]
    assert last["holds_liveness"] is True and last["streams_null"] == [False, False]


@pytest.mark.parametrize("way", ["cancelled", "refused"])
def test_a_waiter_that_gives_up_ends_its_early_pass_first(waiting, way):
    """Guards the `finally` of `installation._setup_wait`: cancelled, or refused because something did not come up,
    the waiter leaves no early pass behind, and starts no finish."""
    installation, root, start = waiting
    _status(root, lead_ready=_CUE)
    process = start("stays")
    _until_file(root / "runs")
    [early] = _runs(root)
    if way == "cancelled":
        process.send_signal(signal.SIGTERM)
    else:
        _status(root, lead_ready=_CUE, health_errors={ENGINEER: "it did not report ready after its start"})
    _output, errors = process.communicate(timeout=60)
    assert process.returncode == (128 + signal.SIGTERM if way == "cancelled" else 6), errors
    with pytest.raises(ProcessLookupError):
        os.kill(early["pid"], 0)
    assert _runs(root) == [early], "a finish was started"


def test_a_waiter_that_runs_out_of_time_ends_its_one_early_pass(waiting, monkeypatch):
    """Guards the same `finally` for the waiter's own time limit, and how `_early_finish` starts the pass: once, with
    every descriptor closed and no stream of the waiter's."""
    from claudlobby.standalone.installation import InstallationError, _setup_wait
    installation, root, _start = waiting
    (root / "early-mode").write_text("stays")
    _status(root, lead_ready=_CUE)
    real, early = subprocess.Popen, []

    def popen(command, *args, **options):
        process = real(command, *args, **options)
        if "--_finish-early" in command:
            early.append((process, command, options))
        return process
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(InstallationError, match="original operation"):
        _setup_wait(installation, _SETUP_BINDING, constructed_env(LIVENESS_FD=-1), seconds=6, read_seconds=5)
    [(process, command, options)] = early  # one, though the cue was read more than once
    assert process.returncode is not None, "the waiter did not wait for its early pass"
    assert command[-len(_FINISH) - 1:] == [*_FINISH, "--_finish-early"]
    assert options["close_fds"] is True and "pass_fds" not in options and options["start_new_session"] is True
    assert {options[stream] for stream in ("stdin", "stdout", "stderr")} == {subprocess.DEVNULL}


def test_the_early_option_is_hidden_and_stands_beside_the_finish_s_binding():
    """Guards `_host_owner_parsers`: `--_finish-early` is a hidden switch of `host owner setup`, off unless given."""
    import argparse
    from claudlobby.commands import _host_owner_parsers as parsers
    parser = argparse.ArgumentParser(exit_on_error=False)
    parsers.register_host_owner(parser.add_subparsers(dest="host_command"))
    plain = parser.parse_args(["owner", "setup", "--_finish-setup", *_SETUP_BINDING])
    early = parser.parse_args(["owner", "setup", "--_finish-setup", *_SETUP_BINDING, "--_finish-early"])
    assert (plain.finish_setup, plain.finish_early) == (_SETUP_BINDING, False)
    assert (early.finish_setup, early.finish_early) == (_SETUP_BINDING, True)
    setup = parser._subparsers._group_actions[0].choices["owner"]._subparsers._group_actions[0].choices["setup"]
    assert [action.help for action in setup._actions if "--_finish-early" in action.option_strings] == [argparse.SUPPRESS]


# --- The early pass, and the finish that follows it ------------------------------------------------------------------

#: The finish's record of a start whose messages are allowed, as its answer shows it, but for the goal.
ALLOWED = {"state": "allowed", "by": "computer", "alias": ALIAS, "renamed": False}


@pytest.fixture
def computer(tmp_path, monkeypatch):
    started = Started(tmp_path, monkeypatch)
    team_run._linux(monkeypatch)
    return started


def _row(computer):
    """The team start's own row: the finish's record (``messages``) and who finishes (``finish``)."""
    with sqlite3.connect(computer.access.path) as conn:
        return json.loads(conn.execute("SELECT payload FROM team_starts").fetchone()[0])


def _early(computer, ids):
    """The early pass as the computer's own waiter starts it, by the start's binding."""
    return computer.finish(ids, unattended=True, early=True)


def _mid_start(computer, monkeypatch, then, *, fails=None):
    """Run the updater's job, and call ``then()`` once in the middle of its restore: at the turn of the first bot after
    the team's lead was seen ready, so that bot and every one after it still come up. With ``fails``, that bot then
    does not come up, for this reason. Returns the job's record and that bot's name."""
    real, turned, raised = operation.restore_consumer, [], []

    def restore(store, key, adapter, current, **options):
        record = store.load()
        row = record["consumers"][key]["intent"]
        lead = current["identities"]["fleets"][TEAM]["manager"]
        if (row.get("bot_binding") and not options.get("ask") and not turned
                and updater.lead_unit(record, TEAM, lead) not in (None, key)):
            turned.append(row["declaration"]["bot"])
            try:
                then()
            except Exception as exc:  # the restore would take it for this bot's own failure
                raised.append(exc)
            if fails is not None:
                raise fails
        return real(store, key, adapter, current, **options)
    with monkeypatch.context() as patch:
        patch.setattr(operation, "restore_consumer", restore)
        record = computer.case.run_job()
    if raised:
        raise raised[0]
    assert turned, "no bot's turn came after the lead's"
    return record, turned[0]


def test_a_team_with_no_goal_can_be_written_to_while_its_other_bots_still_start(computer, monkeypatch):
    """Guards the early pass for a start with no goal (`_team_finished`, `_card_pass`): the permission is written
    while the update restores, the lead may greet, the start still reads launching, and the finish that follows adds
    nothing."""
    from claudlobby import message_context
    channel = team_run.Channel()
    ids = team_run._no_goal_ids(computer, channel, team_run._run(computer, {}, channel))
    seen = {}

    def early():
        record = read_update(computer.case.installation)
        seen.update(phase=record["phase"], cue=record.get("lead_ready"))
        with pytest.raises(message_context.OwnerNotReady):
            message_context.team_opening(computer.root, TEAM)
        seen["answer"] = _early(computer, ids)
        seen.update(start=computer.team(), row=_row(computer), grants=message_grants(computer.access),
                    greets=message_context.team_opening(computer.root, TEAM).person.alias)
    done, _bot_after = _mid_start(computer, monkeypatch, early)
    assert seen["phase"] == "restore" and set(seen["cue"]) == {TEAM} and done["lead_ready"] == seen["cue"]
    assert done["consumers"][seen["cue"][TEAM]["unit"]]["intent"]["declaration"]["bot"] == "lead"
    assert seen["answer"]["state"] == "early_pass" and seen["answer"]["request_id"] == ids["request_id"]
    assert seen["answer"]["messages"] == {**ALLOWED, "goal": {"state": "none"}}
    assert seen["start"] == {"state": "launching", "request_id": ids["request_id"]}
    assert seen["row"]["finish"] == {"starter": "computer"} and seen["grants"] == [(ACTOR_UID, ALIAS)]
    assert seen["greets"] == ALIAS
    assert computer.card.sent == [] and computer.card.registered == [ALIAS]
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert computer.team() == {"state": "running", "request_id": ids["request_id"], "goal": {"state": "none"}}
    finished = computer.finish(ids, unattended=True)
    assert finished["state"] == "setup_complete" and finished["messages"] == seen["answer"]["messages"]
    assert computer.card.sent == [] and computer.card.registered == [ALIAS] and _row(computer) == seen["row"]
    assert message_grants(computer.access) == [(ACTOR_UID, ALIAS)]


def test_a_goal_is_not_sent_by_the_early_pass_and_once_by_the_finish_that_follows(computer, monkeypatch):
    """Guards `_card_pass` with a goal: the early pass allows and leaves the goal as the permission's record has it,
    pending and with no reason, and sends nothing. The finish itself finds messages allowed and sends the goal once."""
    ids = computer.start()
    seen = {}

    def early():
        seen["answer"] = _early(computer, ids)["messages"]
        seen.update(sent=list(computer.card.sent), row=_row(computer))
    done, _bot_after = _mid_start(computer, monkeypatch, early)
    assert done["phase"] == "done" and done["health_errors"] == {}
    assert seen["answer"] == {**ALLOWED, "goal": {"state": "pending"}} and seen["sent"] == []
    assert seen["row"]["messages"]["goal"] == {"request_id": guide.goal_request_id(ids["request_id"]), "state": "pending"}
    assert computer.card.sent == [] and _row(computer) == seen["row"], "nothing more was written until the finish"
    # Here nothing holds the waiter's liveness lock, so the start reads as one that nobody finishes.
    assert computer.team() == {"state": "goal_unsent", "request_id": ids["request_id"]}
    finished = computer.finish(ids, unattended=True)
    assert finished["state"] == "setup_complete" and finished["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    _sent_once(computer)
    assert message_grants(computer.access) == [(ACTOR_UID, ALIAS)] and set(computer.card.registered) == {ALIAS}
    assert computer.team() == {"state": "running", "request_id": ids["request_id"], "goal": {"state": "sent"}}
    computer.finish(ids, unattended=True)
    _sent_once(computer)


def test_an_early_pass_that_runs_again_or_late_adds_nothing(computer, monkeypatch):
    """Guards the other branches of `_card_pass` when early: messages already allowed are left exactly as they are,
    during the restore, after the update is done, and after the finish, and the goal is never its to send."""
    ids = computer.start()
    seen = {}

    def early():
        seen["first"] = _early(computer, ids)["messages"]
        seen["row"] = _row(computer)
        seen["second"] = _early(computer, ids)["messages"]
        seen["row again"] = _row(computer)
    _mid_start(computer, monkeypatch, early)
    assert seen["second"] == seen["first"] and seen["row again"] == seen["row"]
    late = _early(computer, ids)
    assert late["state"] == "early_pass" and late["messages"] == seen["first"] and _row(computer) == seen["row"]
    assert computer.card.sent == [] and computer.card.registered == [ALIAS]
    assert computer.finish(ids, unattended=True)["messages"]["goal"] == {"state": "sent"}
    settled = _row(computer)
    assert _early(computer, ids)["messages"]["goal"] == {"state": "sent"} and _row(computer) == settled
    _sent_once(computer)


def test_an_early_pass_that_only_starts_once_the_update_is_done_still_only_allows(computer):
    """Guards `_team_finished` with early on a record that is healthy and done: it passes by today's own rule, and
    the pass still ends after the permission, so the goal stays for the finish."""
    ids = computer.start()
    computer.case.run_job()
    early = _early(computer, ids)
    assert early["state"] == "early_pass" and early["messages"] == {**ALLOWED, "goal": {"state": "pending"}}
    assert computer.card.sent == []
    assert _row(computer)["messages"]["goal"] == {"request_id": guide.goal_request_id(ids["request_id"]), "state": "pending"}
    assert computer.finish(ids, unattended=True)["messages"]["goal"] == {"state": "sent"}
    _sent_once(computer)


def _lead_and_another(rows):
    """The keys of the lead's row and of another bot's, among a record's rows."""
    bots = {row["intent"]["declaration"]["bot"]: key for key, row in rows.items() if row["intent"].get("bot_binding")}
    return bots["lead"], next(key for name, key in sorted(bots.items()) if name != "lead")


REFUSED = {
    "the lead is not up yet": lambda rows, lead, other: rows[lead].update(restore="pending"),
    "the lead did not come up": lambda rows, lead, other: rows[lead].update(restore="pending", restore_error="not ready"),
    "somebody else started the lead": lambda rows, lead, other: rows[lead].update(outcome="started again since"),
    "the lead answered no mark of this update": lambda rows, lead, other: rows[lead].update(readiness=None),
    "another bot did not come up": lambda rows, lead, other: rows[other].update(restore="pending", restore_error="no"),
    "the lead on the record is another team's": lambda rows, lead, other: rows[lead]["intent"]["declaration"].update(
        fleet="another-team"),
    "the update has not committed yet": lambda rows, lead, other: {"phase": "commit", "maintenance": True},
    "a stage of the update failed": lambda rows, lead, other: {"stage_error": {"stage": "restore", "detail": "synthetic"}},
}


def test_an_early_pass_needs_the_record_s_proof_for_its_own_start_and_writes_nothing_without_it(computer):
    """Guards the refusal of `_team_finished` with early, and `_lead_of`: without the record's proof that this update
    brought the team's lead up, or for a binding that names another start, nothing is registered, allowed or
    recorded, and who finishes stays as it was. The same record with nothing in the way allows. One computer for
    all of it, since a refusal leaves nothing behind."""
    ids = computer.start()
    record = computer.case.run_job()

    def untouched(why):
        row = _row(computer)
        assert "messages" not in row and row["finish"] == {"starter": "computer"}, why
        assert computer.card.registered == [] and computer.card.sent == [], why
        assert message_grants(computer.access) == [], why

    def as_it_restored(rows, **changes):
        """The update's record as it read while it restored: the lead up, with ``changes``."""
        _saved(computer, **{"phase": "restore", "maintenance": False, "stage_error": None, "consumers": rows, **changes})

    for why, change in REFUSED.items():
        rows = deepcopy(record["consumers"])
        as_it_restored(rows, **(change(rows, *_lead_and_another(rows)) or {}))
        with pytest.raises(CommandFailure, match="nothing was allowed"):
            _early(computer, ids)
            pytest.fail(f"an early pass was let through though {why}")
        untouched(why)
        with pytest.raises(CommandFailure, match="healthy DONE"):  # and the finish is refused as it is today
            computer.finish(ids, unattended=True)
        untouched(why)
    as_it_restored(record["consumers"])
    for changed in ({"plan_id": "00000000-0000-4000-8000-0000000000ff"}, {"config_fingerprint": "0" * 64},
                    {"target": "0" * 40}):
        with pytest.raises(CommandFailure):
            _early(computer, {**ids, **changed})
        untouched(f"the binding names another {next(iter(changed))}")
    assert _early(computer, ids)["messages"] == {**ALLOWED, "goal": {"state": "pending"}}
    assert computer.card.sent == [] and message_grants(computer.access) == [(ACTOR_UID, ALIAS)]


@pytest.mark.parametrize("changed", ["binding_snapshot", "owner_revision"])
def test_an_early_pass_after_the_owner_or_the_link_changed_records_nothing_and_the_finish_records_stale(
        computer, monkeypatch, changed):
    """Guards `_card_pass` where the approval no longer stands: the early pass answers stale and leaves the start's
    row as it found it, and the finish that follows records what it records without an early pass."""
    ids = computer.start()
    seen = {}

    def early():
        value = _row(computer)[changed]
        _edit_row(computer, ids["request_id"], **{changed: (value + 1 if changed == "owner_revision" else "other")})
        seen["before"] = _row(computer)
        seen["answer"] = _early(computer, ids)["messages"]
        seen["row"] = _row(computer)
    _mid_start(computer, monkeypatch, early)
    assert seen["answer"]["state"] == "stale"
    assert seen["row"] == seen["before"] and "messages" not in seen["row"], "the early pass recorded an outcome"
    assert computer.finish(ids, unattended=True)["messages"] == seen["answer"]
    assert _row(computer)["messages"] == {"by": "computer", "alias": ALIAS, "renamed": False, "state": "stale",
                                          "reason": "stale_binding", "goal": {"state": "not_sent", "reason": "stale"}}
    assert _row(computer)["finish"] == {"starter": "computer"}
    assert computer.card.registered == [] and computer.card.sent == [] and message_grants(computer.access) == []


def test_a_permission_under_another_name_that_is_gone_by_the_end_does_not_keep_the_finish_from_allowing(
        computer, monkeypatch):
    """Guards `_admit` with early: while the team starts, somebody at the terminal allows messages under another
    name, and takes that back before every bot is up. The early pass, which met that permission, answers that it
    is kept and records no outcome, so the finish allows under the card's name and sends the goal, as it would
    have with no early pass."""
    ids = computer.start()
    other = ("actor_" + "4" * 32, "human:someone-else")
    seen = {}

    def early():
        computer.access.allow_messages(expected_owner=computer.access.current_grant(), fleet_uid=FLEET_UID,
                                       actor_uid=other[0], actor_alias=other[1])
        seen["answer"] = _early(computer, ids)["messages"]
        seen["row"] = _row(computer)
    _mid_start(computer, monkeypatch, early)
    assert (seen["answer"]["state"], seen["answer"]["goal"]) == ("kept", {"state": "not_sent", "reason": "other_grant"})
    # What it leaves is what a finish that was cut off leaves: the name it chose, and no outcome.
    assert seen["row"]["messages"] == {"state": "in_progress", "by": "computer", "alias": ALIAS, "renamed": False,
                                       "goal": {"request_id": guide.goal_request_id(ids["request_id"])}}
    assert seen["row"]["finish"] == {"starter": "computer"} and message_grants(computer.access) == [other]
    assert computer.card.sent == []
    computer.access._revoke_action("message", computer.access.current_grant(), FLEET_UID, None)
    finished = computer.finish(ids, unattended=True)
    assert finished["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    _sent_once(computer)
    assert message_grants(computer.access) == [(ACTOR_UID, ALIAS)]


def test_an_early_pass_that_finds_every_name_taken_records_nothing_and_the_finish_decides(computer, monkeypatch):
    """Guards `_card_pass` where no name is free: the early pass answers so and leaves the start's row as it found
    it, and the finish, which finds the name free by then, allows under it."""
    ids = computer.start()
    base = ALIAS.removeprefix("human:")
    seen = {}

    def early():
        computer.card.names = {base, *(f"{base}-{n}" for n in range(2, 10))}
        seen["before"] = _row(computer)
        seen["answer"] = _early(computer, ids)["messages"]
        seen["row"] = _row(computer)
        computer.card.names = set()
    _mid_start(computer, monkeypatch, early)
    assert seen["answer"]["state"] == "name_taken"
    assert seen["row"] == seen["before"] and "messages" not in seen["row"], "the early pass recorded an outcome"
    assert computer.card.registered == [] and message_grants(computer.access) == []
    assert computer.finish(ids, unattended=True)["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    _sent_once(computer)


def test_a_lead_that_never_comes_up_gets_no_cue_and_no_permission(computer, monkeypatch):
    """Guards the first failure case: no proof, so no cue, no early permission, and the start reads failed with the
    lead among its bots, as today."""
    ids = computer.start()
    record = _bots_that_stay_down(computer, monkeypatch, {"lead": UpdateError("it did not report ready")})
    assert record["phase"] == "done" and len(record["health_errors"]) == 1 and "lead_ready" not in record
    with pytest.raises(CommandFailure, match="nothing was allowed"):
        _early(computer, ids)
    now = computer.team()
    assert now["state"] == "failed" and [bot["name"] for bot in now["bots"]] == ["lead"]
    assert "messages" not in _row(computer) and message_grants(computer.access) == [] and computer.card.registered == []


def test_a_bot_that_fails_after_the_early_pass_leaves_a_failed_start_with_messages_allowed(computer, monkeypatch):
    """Guards the second failure case: the permission that the early pass wrote stands, the start reads failed with
    the bot that did not come up, and no finish runs for an update that left something down, so the goal waits."""
    ids = computer.start()
    seen = {}

    def early():
        seen["answer"] = _early(computer, ids)["messages"]
    record, failed = _mid_start(computer, monkeypatch, early, fails=UpdateError("it did not report ready"))
    assert record["phase"] == "done" and len(record["health_errors"]) == 1 and failed != "lead"
    now = computer.team()
    assert now["state"] == "failed" and [bot["name"] for bot in now["bots"]] == [failed]
    assert seen["answer"] == {**ALLOWED, "goal": {"state": "pending"}}
    assert _row(computer)["messages"]["state"] == "allowed" and message_grants(computer.access) == [(ACTOR_UID, ALIAS)]
    with pytest.raises(CommandFailure, match="healthy DONE"):
        computer.finish(ids, unattended=True)
    assert computer.card.sent == [] and _row(computer)["messages"]["goal"]["state"] == "pending"


def test_a_start_whose_job_died_after_the_early_pass_reads_failed_with_messages_allowed(computer, monkeypatch):
    """Guards the third failure case: the updater's job is gone in the middle of the restore, after the early pass.
    The start reads failed, and the permission stands for the team that is there."""
    ids = computer.start()
    _mid_start(computer, monkeypatch, lambda: _early(computer, ids))
    # The updater's job died before it was done: what it had recorded until then (as in tests/test_team_start.py).
    _saved(computer, phase="restore", stage_error=None, job_outcome=None, job_clock={"pending_at": 1, "entered_at": 1})
    assert computer.team() == {"state": "failed", "request_id": ids["request_id"], "line": team_start.JOB_OVER,
                               "bots": []}
    assert _row(computer)["messages"]["state"] == "allowed" and message_grants(computer.access) == [(ACTOR_UID, ALIAS)]
    assert computer.card.sent == []


def _as_the_waiter_starts_it(computer, monkeypatch, ids, *, gate=None, terminal=False, **more):
    """``host owner setup --_finish-setup IDS`` through the command's own door, with no terminal on stdin unless
    ``terminal``. ``gate`` stands in for the operator gate. What it stands in for is back as it was when it returns,
    since the updater's job may still be running around it."""
    from claudlobby import context
    from claudlobby.commands import host_owner, operator_context
    binding = [ids[key] for key in ("plan_id", "request_id", "config_fingerprint", "target")]
    with monkeypatch.context() as patch:
        for name in host_owner._GENERATED:
            patch.delenv(name, raising=False)
        patch.setattr(host_owner.sys.stdin, "isatty", lambda: terminal)
        patch.setattr(host_owner, "_terminal", lambda root: pytest.fail("a terminal was opened"))
        patch.setattr(context, "resolve_paths", lambda root=None, **_kwargs: computer.computer.paths())
        if gate is not None:
            patch.setattr(operator_context, "require_operator_context", gate)
        return host_owner.dispatch(SimpleNamespace(root=str(computer.root), fleet=None, seed=False, json=False,
                                                   owner_action="setup", finish_setup=binding, target_fleet=None, **more))


def test_an_early_pass_that_its_gate_refuses_leaves_no_mark_and_the_finish_allows_as_ever(computer, monkeypatch):
    """Guards `host_owner.dispatch` and `_unattended_finish` with the early option: the gate gets the short settle
    time, and its refusal records no failure, so the finish that follows finds the start untouched and does all of
    it, under the gate's usual time."""
    ids = computer.start()
    asked, seen = [], {}

    def refuses(root=None, **options):
        asked.append(options)
        raise CommandFailure("unavailable", "operator ancestry could not be verified")

    def early():
        with pytest.raises(CommandFailure, match="operator ancestry"):
            _as_the_waiter_starts_it(computer, monkeypatch, ids, gate=refuses, finish_early=True)
        seen["row"] = _row(computer)
    _mid_start(computer, monkeypatch, early)
    assert asked == [{"settle_s": guide.EARLY_GATE_SETTLE_S}]
    assert "messages" not in seen["row"] and seen["row"]["finish"] == {"starter": "computer"}
    assert computer.card.registered == [] and message_grants(computer.access) == []
    result = _as_the_waiter_starts_it(computer, monkeypatch, ids, gate=lambda root=None, **options: asked.append(options))
    assert asked[1:] == [{}]
    assert result.data["state"] == "setup_complete" and result.data["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    _sent_once(computer)
    assert _row(computer)["finish"] == {"starter": "computer"}


def test_an_early_pass_that_is_cut_off_leaves_what_a_cut_off_finish_leaves(computer, monkeypatch):
    """Guards the waiter's right to end the early pass at any moment: cut off while it registers the name, it leaves
    the name it chose and no failure on record, and the finish carries on with that name and does the rest."""
    ids = computer.start()
    seen = {}

    def dies(alias, check):
        raise KeyboardInterrupt

    def early():
        with monkeypatch.context() as patch:
            patch.setattr(computer.card, "register", dies)
            with pytest.raises(KeyboardInterrupt):
                _as_the_waiter_starts_it(computer, monkeypatch, ids, finish_early=True)
        seen["row"] = _row(computer)
    _mid_start(computer, monkeypatch, early)
    assert seen["row"]["messages"]["state"] == "in_progress" and seen["row"]["messages"]["alias"] == ALIAS
    assert seen["row"]["finish"] == {"starter": "computer"} and message_grants(computer.access) == []
    result = _as_the_waiter_starts_it(computer, monkeypatch, ids)
    assert result.data["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    _sent_once(computer)
    assert message_grants(computer.access) == [(ACTOR_UID, ALIAS)] and _row(computer)["finish"] == {"starter": "computer"}


def test_only_the_computer_s_own_finish_with_no_terminal_takes_the_early_option(computer, monkeypatch):
    """Guards where `--_finish-early` counts: at a terminal, from a page's run or without the unattended finish it is
    refused before anything is read or written."""
    ids = computer.start()
    computer.case.run_job()
    for others in ({}, {"unattended": True, "consent": object()}):
        with pytest.raises(CommandFailure, match="computer's own"):
            computer.finish(ids, early=True, **others)
    with pytest.raises(CommandFailure, match="computer's own"):
        _as_the_waiter_starts_it(computer, monkeypatch, ids, terminal=True, finish_early=True)
    assert "messages" not in _row(computer) and computer.card.registered == [] and computer.card.sent == []


def test_an_early_pass_is_refused_for_the_older_guided_setup_and_its_finish_is_as_it_was(setup_authority, monkeypatch):  # noqa: F811
    """Guards `run` with early: a Launch's card says "once the team is running", so its finish has no early pass. The
    refusal writes nothing, records no failure, and the Launch's own finish then allows and sends as ever."""
    from claudlobby.commands import host_owner, operator_context
    from claudlobby.commands.host_owner_setup import _keep
    _engine, grant, request, _record = marked_setup(setup_authority, monkeypatch)
    access = setup_authority[1]
    _keep(access, grant, {"starter": "computer"}, key="finish")
    before = preview_payload(access, grant)
    monkeypatch.setattr(guide, "_CardEffects", lambda *_: pytest.fail("a Launch's finish ran early"))
    for name in host_owner._GENERATED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(host_owner.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(host_owner, "_terminal", lambda root: pytest.fail("a terminal was opened"))
    monkeypatch.setattr(operator_context, "_read_operator_context", lambda root=None, **_: None)
    with pytest.raises(CommandFailure, match="only a team start"):
        host_owner.dispatch(SimpleNamespace(root=str(access.root), fleet=None, seed=False, json=False, owner_action="setup",
                                            finish_setup=list(request.values()), target_fleet=None, finish_early=True))
    assert preview_payload(access, grant) == before and message_grants(access) == []
    card = FakeCard(access)
    monkeypatch.setattr(guide, "_CardEffects", lambda *_: card)
    result = _unattended(access, request, monkeypatch)
    assert result.data["messages"] == {**ALLOWED, "goal": {"state": "sent"}}
    assert len(card.sent) == 1 and preview_payload(access, grant)["finish"] == {"starter": "computer"}
