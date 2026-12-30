"""What `host doctor` says about Claude Code (#1639): which program bots start,
other installs, how the last update went, and which bots still run an older one.

Hermetic: every program is a stub named by path or by CLAUDE_BIN, every record
is made up, and no test asks this computer which Claude Code it has.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudlobby import claude_doctor, claude_version, native_session
from tests.conftest import _write_exec, constructed_env
from tests.test_update_claude_code_verify import broken_stub, healthy

REPO = Path(__file__).resolve().parent.parent
DOOR = REPO / "claudlobby/_runtime_scripts/claude-version.sh"
NOW = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)
LOG = "/srv/lobby/state/claude-update.log"
RETRY = "claudlobby host update runtime"


def seen(version="2.1.358", *, state="measured", source="staged",
         path="/srv/lobby/state/bin/claude", why=None):
    return claude_version.Report(source=source, path=path, launch_path="/usr/bin:/bin",
                                 state=state, version=version, why=why)


def record(outcome="updated", before="2.1.350", after="2.1.358", why=None,
           age=timedelta(hours=8)):
    return {"at": (NOW - age).isoformat(), "outcome": outcome, "from": before,
            "to": after, "why": why}


def line(starts=None, others=(), last=None, *, broken=False, updates_on=True):
    return claude_doctor.host_line(starts or seen(), list(others), last, record_broken=broken,
                                   updates_on=updates_on, log=LOG, now=NOW)


def installed(folder, version="2.1.358", name="claude"):
    """Another install, on disk as of now: its change time is when it landed."""
    program = folder / name
    program.write_text("")
    return seen(version, source=None, path=str(program))


def beside(others, outcome="updated", *, ran=timedelta(hours=1), at=None, source="path",
           updates_on=True):
    """The computer's line when bots start 2.1.240 and ``others`` are installed too.

    The last run of the update ended at ``at``, else ``ran`` from now (negative
    is before the installs landed). An outcome of None is no record at all.
    """
    at = at or datetime.now(timezone.utc) + ran
    last = None if outcome is None else {"at": at.isoformat(), "outcome": outcome,
                                         "from": "2.1.240", "to": "2.1.240", "why": None}
    return claude_doctor.host_line(
        seen("2.1.240", source=source, path="/usr/bin/claude"), list(others), last,
        record_broken=False, updates_on=updates_on, log=LOG, now=at + timedelta(minutes=5))


# --- the computer's line -------------------------------------------------------


def test_the_normal_case_names_the_program_and_the_last_update():
    status, text = line(last=record())
    assert status == "pass"
    assert text == ("bots start 2.1.358 (/srv/lobby/state/bin/claude). "
                    "Last update 20 Jan 04:00: 2.1.350 → 2.1.358")


def test_an_update_that_changed_nothing_says_the_version_it_is_on():
    status, text = line(last=record("unchanged", "2.1.358", "2.1.358"))
    assert status == "pass" and text.endswith("Last update 20 Jan 04:00: already on 2.1.358")


def test_a_newer_program_that_bots_start_leaves_an_older_install_as_information():
    other = seen("2.1.240", source=None, path="/home/x/.npm-global/bin/claude")
    status, text = line(seen(source="path", path="/usr/bin/claude"), [other], record())
    assert status == "pass"
    assert "Also installed, started by no bot: 2.1.240 (/home/x/.npm-global/bin/claude)" in text


@pytest.mark.parametrize("source", ["path", "staged"])
def test_an_older_program_that_bots_start_beside_a_newer_one_is_a_warning(tmp_path, source):
    other = installed(tmp_path)
    status, text = beside([other], source=source)
    assert status == "warn"
    assert "bots start 2.1.240 (/usr/bin/claude), but 2.1.358 is also installed" in text
    assert f"The last daily update did not bring the bots' copy up. Log: {LOG}. " in text
    assert "Remove the copy nobody uses, or name one with CLAUDE_BIN" in text
    assert RETRY not in text, "the run that did not help is not offered again"


@pytest.mark.parametrize("outcome", ["updated", "unchanged", "failed", "blocked"])
def test_every_way_a_run_ends_counts_as_a_run_since_the_copy_landed(tmp_path, outcome):
    status, text = beside([installed(tmp_path)], outcome)
    assert status == "warn" and "did not bring the bots' copy up" in text
    assert text.count(LOG) == 1 and "Update the copy bots start" not in text


def test_a_newer_copy_that_landed_after_the_last_update_is_information(tmp_path):
    status, text = beside([installed(tmp_path)], ran=timedelta(hours=-1))
    assert status == "pass"
    assert f"but 2.1.358 is also installed ({tmp_path / 'claude'})" in text
    assert "The next daily update brings the bots' copy up" in text
    assert RETRY not in text


@pytest.mark.parametrize("outcome", [None, "running"])
def test_until_a_run_has_ended_a_newer_copy_is_information(tmp_path, outcome):
    status, text = beside([installed(tmp_path)], outcome)
    assert status == "pass" and "The next daily update brings the bots' copy up" in text
    assert f"Update the copy bots start: {RETRY}" not in text


def test_with_the_daily_update_off_a_newer_copy_is_a_warning_however_new(tmp_path):
    status, text = beside([installed(tmp_path)], ran=timedelta(hours=-1), updates_on=False)
    assert status == "warn" and f"Update the copy bots start: {RETRY}" in text
    assert "The next daily update" not in text


def test_the_warning_names_the_copy_the_last_run_had_already_seen(tmp_path):
    missed = installed(tmp_path, "2.1.300", "claude-a")
    time.sleep(0.05)  # a file's change time moves in steps of a few milliseconds
    between = datetime.now(timezone.utc)
    time.sleep(0.05)
    late = installed(tmp_path, "2.1.358", "claude-b")
    status, text = beside([late, missed], at=between)
    assert status == "warn" and "but 2.1.300 is also installed" in text
    assert f"Also installed, started by no bot: 2.1.358 ({late.path})" in text


def test_versions_are_compared_as_numbers_not_as_text(tmp_path):
    other = installed(tmp_path, "2.1.1000")
    assert beside([other])[0] == "warn"


@pytest.mark.parametrize("source,words", [
    ("env", "pinned by CLAUDE_BIN; the daily update does not move it"),
    ("setup", "the copy website setup installed; the daily update does not move it"),
])
def test_a_pinned_program_is_information_even_beside_a_newer_install(source, words):
    other = seen("2.1.358", source=None, path="/usr/bin/claude")
    status, text = line(seen("2.1.350", source=source, path="/srv/pin/claude"), [other],
                        record("skipped", None, None, "pinned"))
    assert status == "pass" and words in text and RETRY not in text


def test_an_install_whose_version_cannot_be_read_is_still_named():
    other = seen(None, state="failed", source=None, path="/usr/bin/claude", why="exited 1")
    status, text = line(last=record(), others=[other])
    assert status == "pass" and "/usr/bin/claude (version not readable)" in text


def test_a_failed_update_warns_with_the_reason_the_log_and_the_retry():
    status, text = line(last=record("failed", "2.1.350", None, "npm exit 1"))
    assert status == "warn"
    assert f"The update failed 20 Jan 04:00: npm exit 1. Log: {LOG}. Retry: {RETRY}" in text


@pytest.mark.parametrize("state,why", [
    ("failed", "/usr/bin/claude --version exited 1: Error"),
    ("missing", "no claude binary resolved"),
])
def test_a_program_that_does_not_run_fails(state, why):
    status, text = line(seen(None, state=state, source="path", path="/usr/bin/claude", why=why),
                        last=record())
    assert status == "fail"
    assert f"the program bots start does not run ({why}): a bot that restarts will not come back" in text
    assert f"Repair: {RETRY}" in text


def test_a_pinned_program_that_does_not_run_is_repaired_at_the_pin():
    status, text = line(seen(None, state="failed", source="env", why="exited 1"))
    assert status == "fail" and "set CLAUDE_BIN to a program that runs" in text
    assert f"Repair: {RETRY}" not in text


def test_a_version_that_could_not_be_read_is_a_warning_not_a_failure():
    status, text = line(seen(None, state="unread", why="--version did not finish within 10s"),
                        last=record())
    assert status == "warn"
    assert "could not read the version bots start: --version did not finish within 10s" in text


def test_no_record_yet_is_information_and_says_when_nothing_updates():
    status, text = line()
    assert status == "pass" and text.endswith("No update recorded yet")
    status, text = line(updates_on=False)
    assert status == "pass" and text.endswith("The daily update is off, so nothing updates it")


def test_a_newer_copy_beside_an_update_that_has_stopped_running_gets_no_promise(tmp_path):
    now = datetime.now(timezone.utc)
    last = {"at": (now - timedelta(days=8)).isoformat(), "outcome": "unchanged",
            "from": "2.1.240", "to": "2.1.240", "why": None}
    status, text = claude_doctor.host_line(
        seen("2.1.240", source="path", path="/usr/bin/claude"), [installed(tmp_path)], last,
        record_broken=False, updates_on=True, log=LOG, now=now)
    assert status == "warn" and "The next daily update" not in text
    assert f"Run it by hand: {RETRY}" in text


def test_an_update_that_is_on_and_has_no_record_is_dated_by_its_log(tmp_path):
    log = tmp_path / "claude-update.log"
    log.write_text("x")

    def at(days, updates_on=True):
        when = (NOW - timedelta(days=days)).timestamp()
        os.utime(log, (when, when))
        return claude_doctor.host_line(seen(), [], None, record_broken=False,
                                       updates_on=updates_on, log=log, now=NOW)

    assert at(1) == ("pass", "bots start 2.1.358 (/srv/lobby/state/bin/claude). No update recorded yet")
    status, text = at(8)
    assert status == "warn"
    assert f"The daily update last ran 12 Jan 12:00, going by its log. Log: {log}. Run it by hand: {RETRY}" in text
    assert at(8, updates_on=False)[0] == "pass"


def test_an_old_record_warns_only_while_the_daily_update_is_on():
    old = record(age=timedelta(days=8))
    status, text = line(last=old)
    assert status == "warn"
    assert f"The daily update last ran 12 Jan 12:00. Log: {LOG}. Run it by hand: {RETRY}" in text
    status, text = line(last=old, updates_on=False)
    assert status == "pass" and "The daily update is off" in text


def test_a_run_that_has_not_ended_is_told_apart_from_one_that_never_did():
    status, text = line(last=record("running", "2.1.358", None, age=timedelta(minutes=10)))
    assert status == "pass" and "has not ended yet" in text
    status, text = line(last=record("running", "2.1.358", None, age=timedelta(hours=3)))
    assert status == "warn" and "did not finish" in text and RETRY in text


def test_an_update_that_needs_a_person_warns_with_what_to_do():
    why = "staged updates are off but bots still start the staged copy"
    status, text = line(last=record("blocked", "2.1.358", None, why))
    assert status == "warn" and why in text


def test_a_record_that_cannot_be_read_is_said_and_not_a_warning():
    status, text = line(broken=True)
    assert status == "pass" and text.endswith("The update record cannot be read")


@pytest.mark.parametrize("content,broken", [
    (None, False),
    ("{not json", True),
    ('{"at":"2026-01-20T04:00:00+00:00","outcome":"exploded","from":null,"to":null,"why":null}', True),
    ('{"at":"yesterday","outcome":"updated","from":null,"to":null,"why":null}', True),
    ("x" * 9000, True),
])
def test_the_record_is_read_or_said_to_be_unreadable(tmp_path, content, broken):
    path = tmp_path / "claude-update.json"
    if content is not None:
        path.write_text(content)
    assert claude_doctor.read_record(path) == (None, broken)


def test_a_record_as_the_update_job_writes_it_is_read(tmp_path):
    path = tmp_path / "claude-update.json"
    path.write_text('{"at":"2026-01-20T04:00:00-05:00","outcome":"updated",'
                    '"from":"2.1.350","to":"2.1.358","why":null}\n')
    found, broken = claude_doctor.read_record(path)
    assert not broken and (found["outcome"], found["from"], found["to"]) == ("updated", "2.1.350", "2.1.358")


# --- the fleet's line ----------------------------------------------------------


def bot(name, version="2.1.358", *, running=True, starts="2.1.358"):
    return {"bot": name, "running": running, "version": version, "starts": starts}


def test_every_bot_on_the_version_a_start_picks():
    rows = [bot(f"alpha-{n}") for n in range(1, 7)]
    assert claude_doctor.bots_line(rows) == ("pass", "6 of 6 bots run 2.1.358")


def test_bots_on_an_older_version_are_named_and_left_alone():
    rows = [bot("alpha-1", "2.1.350"), bot("alpha-2", "2.1.350"),
            *[bot(f"alpha-{n}") for n in range(3, 7)]]
    status, text = claude_doctor.bots_line(rows)
    assert status == "pass"
    assert text == "4 of 6 bots run 2.1.358. alpha-1, alpha-2 run 2.1.350 until their next start"
    assert "restart" not in text


def test_one_older_bot_and_bots_that_are_down_or_unknown_are_counted_apart():
    rows = [bot("alpha-1", "2.1.350"), bot("alpha-2"), bot("alpha-3", None, running=False),
            bot("alpha-4", None, running=None)]
    assert claude_doctor.bots_line(rows) == (
        "pass", "1 of 4 bots run 2.1.358. alpha-1 runs 2.1.350 until its next start."
                " 1 not running, 1 not known")


def test_without_a_version_to_compare_with_the_versions_are_counted():
    rows = [bot("alpha-1", "2.1.350", starts=None), bot("alpha-2", starts=None),
            bot("alpha-3", starts=None)]
    assert claude_doctor.bots_line(rows) == ("pass", "1 bot runs 2.1.350, 2 bots run 2.1.358")


def test_bots_with_their_own_pins_are_each_compared_with_their_own_start():
    rows = [bot("alpha-1"), bot("alpha-2", "2.1.350", starts="2.1.350")]
    assert claude_doctor.bots_line(rows) == (
        "pass", "2 of 2 bots run what their next start picks")


def test_a_fleet_without_claude_bots_has_no_line():
    assert claude_doctor.bots_line([]) is None


# --- the version a running session runs ----------------------------------------


def session(tmp_path, *, pid, version="2.1.350", receipt_session=None, record_session=None,
            record_cwd=None, write_record=True, started=None):
    """A bot's receipt and Claude Code's record for the process it names."""
    bot_dir = (tmp_path / "bot").resolve()
    account = (tmp_path / "account").resolve()
    (bot_dir / "data").mkdir(parents=True, exist_ok=True)
    (account / "sessions").mkdir(parents=True, exist_ok=True)
    sid = "11111111-2222-3333-4444-555555555555"
    (bot_dir / "data" / native_session.NAME).write_text(json.dumps({
        "schema": 1, "session_id": receipt_session or sid, "transcript": str(account / "t.jsonl"),
        "account": str(account), "cwd": str(bot_dir), "label": "bot", "tmpdir": str(tmp_path),
        "process": f"1:{pid}", "pending": False, "checkpoint": None}))
    if write_record:
        (account / "sessions" / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "sessionId": record_session or sid, "cwd": record_cwd or str(bot_dir),
            "version": version, **({} if started is None else {"procStart": started})}))
    return bot_dir


def test_a_running_session_says_its_version(tmp_path):
    bot_dir = session(tmp_path, pid=os.getpid())
    assert native_session.running_version(bot_dir) == (True, "2.1.350")


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs a Linux process table")
def test_a_reused_process_id_is_not_the_bots_session(tmp_path):
    mine = Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19]
    assert native_session.running_version(session(tmp_path, pid=os.getpid(), started=mine)) == (True, "2.1.350")
    assert native_session.running_version(session(tmp_path, pid=os.getpid(), started="1")) == (False, None)


def test_a_process_that_is_gone_is_not_running(tmp_path):
    gone = subprocess.Popen(["true"])
    gone.wait()
    assert native_session.running_version(session(tmp_path, pid=gone.pid)) == (False, None)


@pytest.mark.parametrize("change", [
    {"record_session": "99999999-2222-3333-4444-555555555555"},
    {"record_cwd": "/somewhere/else"},
    {"write_record": False},
    {"version": "latest"},
])
def test_a_record_that_does_not_name_this_session_leaves_the_version_unknown(tmp_path, change):
    bot_dir = session(tmp_path, pid=os.getpid(), **change)
    assert native_session.running_version(bot_dir) == (None, None)


def test_a_bot_without_a_receipt_is_unknown(tmp_path):
    (tmp_path / "bot" / "data").mkdir(parents=True)
    assert native_session.running_version((tmp_path / "bot").resolve()) == (None, None)
    assert native_session.running_version(tmp_path / "never-composed") == (None, None)


# --- the other installs --------------------------------------------------------


def install(directory: Path, version: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    _write_exec(directory / "claude", healthy(version))
    return directory / "claude"


def test_other_installs_are_each_program_on_the_launch_path_once(tmp_path):
    root = tmp_path / "root"
    staged = install(root / "state/claude/versions/2.1.358/bin", "2.1.358")
    old = install(root / "state/claude/versions/2.1.350/bin", "2.1.350")
    launched = root / "state/bin/claude"
    launched.parent.mkdir(parents=True)
    launched.symlink_to(staged)
    system = install(tmp_path / "usr/bin", "2.1.240")
    (tmp_path / "bin").symlink_to(tmp_path / "usr/bin")          # the same file by another name
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept/claude").symlink_to(old)                    # a kept staged version
    (tmp_path / "launched").mkdir()
    (tmp_path / "launched/claude").symlink_to(launched)           # the program bots start
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "claude").write_text("not a program")
    starts = seen(path=str(launched))._replace(launch_path=os.pathsep.join(str(p) for p in (
        tmp_path / "usr/bin", tmp_path / "bin", tmp_path / "kept", tmp_path / "launched",
        plain, tmp_path / "absent")))
    asked = []

    def measure(binary):
        asked.append(binary)
        return seen("2.1.240", source=None, path=binary)

    found = claude_doctor.other_installs(starts, root, measure)
    assert [r.path for r in found] == [str(system)]
    assert asked == [str(system)]


# --- the door's report ---------------------------------------------------------


def door(tmp_path: Path, *args: str, **env) -> dict:
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    r = subprocess.run(["bash", str(DOOR), "--report", *args], capture_output=True, text=True,
                       timeout=60,
                       env=constructed_env(HOME=tmp_path / "home", CLAUDLOBBY_ROOT=root, **env))
    assert r.returncode == 0, r.stderr
    return dict(row.split("=", 1) for row in r.stdout.splitlines())


def stub(tmp_path: Path, script: str, name="claude-stub") -> Path:
    path = tmp_path / name
    _write_exec(path, script)
    return path


def test_the_report_names_what_a_start_runs_and_where_it_came_from(tmp_path):
    pin = stub(tmp_path, healthy("2.1.279"))
    found = door(tmp_path, CLAUDE_BIN=pin)
    assert (found["source"], found["path"], found["state"], found["version"]) == (
        "env", str(pin), "measured", "2.1.279")
    assert f"{tmp_path}/home/.local/bin" in found["launch_path"].split(":")


def test_the_report_knows_the_staged_link(tmp_path):
    link = tmp_path / "root/state/bin/claude"
    link.parent.mkdir(parents=True)
    link.symlink_to(stub(tmp_path, healthy("2.1.280")))
    found = door(tmp_path)
    assert (found["source"], found["version"]) == ("staged", "2.1.280")


def test_the_report_tells_a_failing_program_from_one_that_was_not_read(tmp_path):
    failing = door(tmp_path, str(stub(tmp_path, broken_stub("stderr"), "failing")))
    assert failing["state"] == "failed" and "exited 1" in failing["why"] and "source" not in failing
    hung = door(tmp_path, str(stub(tmp_path, "#!/bin/bash\nsleep 30\n", "hung")),
                CLAUDE_VERSION_TIMEOUT_S="1")
    assert hung["state"] == "unread" and "did not finish" in hung["why"]
    assert door(tmp_path, "")["state"] == "missing"


def test_a_reason_of_several_lines_stays_one_line(tmp_path):
    found = door(tmp_path, str(stub(tmp_path, "#!/bin/bash\nprintf 'a\\rb\\n' >&2\nexit 1\n")))
    assert found["state"] == "failed" and "\r" not in found["why"]


def paths(tmp_path: Path):
    from claudlobby.paths import Paths
    from tests.package_fixtures import source_package

    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    return Paths(root=root, package=replace(source_package(), native=DOOR.parent))


def test_the_python_side_carries_the_report(tmp_path, monkeypatch):
    pin = stub(tmp_path, healthy("2.1.279"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_BIN", str(pin))
    found = claude_version.report(paths(tmp_path))
    assert (found.source, found.path, found.state, found.version, found.why) == (
        "env", str(pin), "measured", "2.1.279", None)


# --- the whole check, as the host command uses it ------------------------------


def fleet(**bots):
    return SimpleNamespace(name="alpha", bots={
        name: SimpleNamespace(agent_cli=cli, env={}) for name, cli in bots.items()})


def checker(tmp_path, monkeypatch, **options):
    pin = stub(tmp_path, healthy("2.1.358"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    (paths(tmp_path).root / ".env").write_text(f"CLAUDE_BIN={pin}\n")
    monkeypatch.setattr(claude_doctor, "other_installs", lambda *a, **k: [])
    return claude_doctor.ClaudeCode(paths(tmp_path), now=NOW, **options)


def test_a_fleets_claude_bots_get_one_line_and_rows(tmp_path, monkeypatch):
    from claudlobby.doctor import DoctorReport

    runs = []
    real = claude_version.report
    monkeypatch.setattr(claude_version, "report",
                        lambda *a, **k: runs.append(1) or real(*a, **k))
    monkeypatch.setattr(native_session, "running_version",
                        lambda bot_dir: (True, "2.1.350") if bot_dir.name == "one" else (False, None))
    claude = checker(tmp_path, monkeypatch)
    report = DoctorReport()
    claude.check_fleet(fleet(one="claude", two="claude", other="codex"), report)
    claude.check_fleet(fleet(three="claude"), DoctorReport())
    assert [(c.name, c.status) for c in report.checks] == [("claude-code-running", "pass")]
    assert claude.fleets["alpha"] == [{"bot": "three", "running": False, "version": None}]
    status, text = claude.host_check()
    assert status == "pass" and text.startswith("bots start 2.1.358")
    assert len(runs) == 1, "one program start per doctor run, not per bot or fleet"
    shown = claude.as_dict()
    assert shown["starts"]["version"] == "2.1.358" and shown["starts"]["pinned_by"] == "CLAUDE_BIN"
    assert shown["last_update"] is None and shown["other_installs"] == []


def test_a_check_that_breaks_is_a_warning_never_a_crash(tmp_path, monkeypatch):
    from claudlobby.doctor import DoctorReport

    def broken(*a, **k):
        raise RuntimeError("boom")

    claude = checker(tmp_path, monkeypatch)
    monkeypatch.setattr(claude_version, "report", broken)
    report = DoctorReport()
    claude.check_fleet(fleet(one="claude"), report)
    assert [(c.name, c.status) for c in report.checks] == [("claude-code-running", "warn")]
    assert claude.host_check() == ("warn", "could not be checked: boom")
    assert claude.as_dict() == {"error": "boom"}


# --- what each bot starts ------------------------------------------------------

RUNS = seen("2.1.358")
BROKEN = seen(None, state="failed", source="path", path="/usr/bin/claude", why="exit 1")


def own(path, version="2.1.358", **about):
    return seen(version, source=None, path=path, **about)


def computer(tmp_path, monkeypatch, *, default=RUNS, programs=()):
    """A doctor run whose programs are made up: ``default`` for a bot that names none."""
    asked, known = [], {one.path: one for one in programs}

    def report(paths, binary=None, **options):
        asked.append(binary)
        return default if binary is None else known[binary]

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.setattr(claude_version, "report", report)
    monkeypatch.setattr(claude_doctor, "other_installs", lambda *a, **k: [])
    monkeypatch.setattr(native_session, "running_version", lambda bot_dir: (False, None))
    return claude_doctor.ClaudeCode(paths(tmp_path), now=NOW), asked


def checked(claude, **envs):
    """The computer's line, after one fleet whose bots have these ``env:`` in fleet.yaml."""
    from claudlobby.doctor import DoctorReport

    report = DoctorReport()
    claude.check_fleet(SimpleNamespace(name="alpha", bots={
        name: SimpleNamespace(agent_cli="claude", bot_id=name, env=env, secret_files={})
        for name, env in envs.items()}), report)
    assert not [check for check in report.checks if "could not be checked" in check.detail]
    return claude.host_check()


def test_the_computers_program_that_no_bot_starts_is_no_failure(tmp_path, monkeypatch):
    claude, asked = computer(tmp_path, monkeypatch, default=BROKEN, programs=[own("/opt/a/claude")])
    named = {"CLAUDE_BIN": "/opt/a/claude"}
    status, text = checked(claude, one=named, two=named)
    assert status == "pass"
    assert text.startswith("bots start 2.1.358 (/opt/a/claude), pinned by CLAUDE_BIN")
    assert asked == ["/opt/a/claude"], "one start, and none of the program nobody uses"


def test_a_bots_own_program_that_does_not_run_fails_with_its_name(tmp_path, monkeypatch):
    broken = own("/opt/b/claude", None, state="failed", why="exit 1")
    claude, _asked = computer(tmp_path, monkeypatch, programs=[broken])
    status, text = checked(claude, one={}, two={"CLAUDE_BIN": "/opt/b/claude"})
    assert status == "fail" and text.startswith("bots start 2.1.358")
    assert ("alpha/two: the program CLAUDE_BIN names does not run (exit 1), "
            "so a restart will not bring it back") in text
    assert claude.as_dict()["bot_programs"] == [
        {"path": "/opt/b/claude", "version": None, "why": "exit 1", "bots": ["alpha/two"]}]


def test_claude_bin_from_a_bots_env_file_is_that_bots_program(tmp_path, monkeypatch):
    broken = own("/opt/b/claude", None, state="missing", why="not found")
    claude, _asked = computer(tmp_path, monkeypatch, programs=[broken])
    folder = paths(tmp_path).bot_runtime("two")
    folder.mkdir(parents=True)
    (folder / ".env").write_text("CLAUDE_BIN=/opt/b/claude\n")
    status, text = checked(claude, one={}, two={})
    assert status == "fail" and "alpha/two: the program CLAUDE_BIN names does not run" in text


@pytest.mark.parametrize("level", ["yaml", "env file"])
def test_claude_bin_under_a_folder_of_the_installation_is_read_as_a_start_reads_it(tmp_path, monkeypatch, level):
    program = str(tmp_path / "root" / "tools" / "claude")
    claude, asked = computer(tmp_path, monkeypatch, programs=[own(program)])
    written = "$CLAUDLOBBY_ROOT/tools/claude"
    if level == "env file":
        (paths(tmp_path).root / ".env").write_text(f'CLAUDE_BIN="{written}"\n')
    status, _text = checked(claude, one={"CLAUDE_BIN": written} if level == "yaml" else {})
    assert status == "pass" and asked == [program]


@pytest.mark.parametrize("in_file, in_yaml", [("/opt/b/claude", "/opt/a/claude"), ("/opt/a/claude", "/opt/b/claude")])
def test_a_program_named_in_an_env_file_beats_the_one_fleet_yaml_names(tmp_path, monkeypatch, in_file, in_yaml):
    """A start loads bot.conf first and the .env levels after it."""
    programs = [own("/opt/a/claude"), own("/opt/b/claude", None, state="failed", why="exit 1")]
    claude, asked = computer(tmp_path, monkeypatch, programs=programs)
    (paths(tmp_path).root / ".env").write_text(f"CLAUDE_BIN={in_file}\n")
    status, _text = checked(claude, one={"CLAUDE_BIN": in_yaml})
    assert asked == [in_file]
    assert status == ("fail" if in_file == "/opt/b/claude" else "pass")


def test_an_empty_value_in_an_env_file_unsets_what_fleet_yaml_names(tmp_path, monkeypatch):
    claude, asked = computer(tmp_path, monkeypatch)
    (paths(tmp_path).root / ".env").write_text("CLAUDE_BIN=\n")
    status, _text = checked(claude, one={"CLAUDE_BIN": "/opt/a/claude"})
    assert status == "pass" and asked == [None]


def test_a_program_in_an_env_file_counts_where_fleet_yaml_names_an_empty_one(tmp_path, monkeypatch):
    claude, asked = computer(tmp_path, monkeypatch, programs=[own("/opt/a/claude")])
    (paths(tmp_path).root / ".env").write_text("CLAUDE_BIN=/opt/a/claude\n")
    status, _text = checked(claude, one={"CLAUDE_BIN": ""})
    assert status == "pass" and asked == ["/opt/a/claude"]


@pytest.mark.parametrize("level", ["yaml", "env file"])
def test_a_program_under_the_home_folder_is_read_as_the_sessions_shell_reads_it(tmp_path, monkeypatch, level):
    program = str(tmp_path / "home" / "bin" / "claude")
    claude, asked = computer(tmp_path, monkeypatch, programs=[own(program)])
    if level == "env file":
        (paths(tmp_path).root / ".env").write_text("CLAUDE_BIN=~/bin/claude\n")
    status, _text = checked(claude, one={"CLAUDE_BIN": "~/bin/claude"} if level == "yaml" else {})
    assert status == "pass" and asked == [program]


def test_claude_bin_that_needs_a_shell_is_not_known_and_never_a_failure(tmp_path, monkeypatch):
    claude, asked = computer(tmp_path, monkeypatch)
    status, text = checked(claude, one={}, two={"CLAUDE_BIN": "$NOWHERE/claude"})
    assert status == "pass"
    assert "What alpha/two starts is not known: CLAUDE_BIN needs a shell to be read" in text
    assert asked == [None]


def test_bots_with_different_programs_and_none_on_the_computers_are_each_named(tmp_path, monkeypatch):
    claude, asked = computer(tmp_path, monkeypatch, default=BROKEN,
                             programs=[own("/opt/a/claude"), own("/opt/b/claude", "2.1.350")])
    status, text = checked(claude, one={"CLAUDE_BIN": "/opt/a/claude"}, two={"CLAUDE_BIN": "/opt/b/claude"})
    assert status == "pass" and None not in asked
    assert "alpha/one starts 2.1.358 (/opt/a/claude), named by CLAUDE_BIN" in text
    assert "alpha/two starts 2.1.350 (/opt/b/claude), named by CLAUDE_BIN" in text
