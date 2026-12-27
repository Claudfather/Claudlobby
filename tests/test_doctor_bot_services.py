"""`host doctor` names every bot that should run and does not, and says what to type (#944)."""

from __future__ import annotations

import argparse
import json
import platform
import re
import shlex
import subprocess
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest

from claudlobby import composer, doctor, planned_restart, status, supervision
from claudlobby.commands._parsers import register_subparsers
from claudlobby.reference_hints import APPLY_SETTINGS
from claudlobby.standalone.supervisor_systemd import Systemd
from claudlobby.stop_record import record_path, write_stop
from claudlobby.supervision_inventory import Adapter

_RUNNING = (True, "active", True)
_ENDED = (False, "inactive", True)
_UNENROLLED = (False, "inactive", False)
_START = "claudlobby --fleet example bot start worker"
# `bot start` refuses an enrolled bot whose session answers "unknown"; stopped first, it takes the bot.
_STOP_THEN_START = ["claudlobby --fleet example bot stop worker --now", _START]


_LOOK = status._check_tmux_sessions  # the real look: an Estate puts a stand-in over it


class Estate:
    """An installed team whose native facts each test states itself."""

    def __init__(self, root, monkeypatch, *bots, system="Linux"):
        self.root, self.monkeypatch, self.observed, self.live = root, monkeypatch, {}, set()
        self.verdict = None
        bots = bots or ("worker",)
        for bot in bots:
            (self.bot_dir(bot) / "data").mkdir(parents=True)
            (self.bot_dir(bot) / "logs").mkdir()
            (self.bot_dir(bot) / "logs" / "startup.log").write_text("boot\n")
            (self.bot_dir(bot) / "bot.conf").write_text(f'BOT_SERVICE="com.test.{bot}"\n')
            self.observed[bot] = _RUNNING
            self.live.add(bot)
        self.paths = SimpleNamespace(package=SimpleNamespace(installation=object()), root=root,
                                     bot_runtime=self.bot_dir, runtime_bots=root / "bots",
                                     fleet_yaml=root / "fleet.yaml", projects_yaml=root / "projects.yaml")
        self.fleet = SimpleNamespace(name="example", service_prefix="com.test",
                                     bots={bot: object() for bot in bots})
        self.declare(*bots)
        monkeypatch.setattr(platform, "system", lambda: system)
        monkeypatch.setattr(status, "_current_service_observations", lambda *args: dict(self.observed))
        monkeypatch.setattr(status, "_check_tmux_sessions", lambda *args: set(self.live))
        monkeypatch.setattr(doctor, "_start_verdict", lambda paths, label: self.verdict)

    def bot_dir(self, bot):
        return self.root / "bots" / bot

    def declare(self, *bots):
        rows = "".join(f"    {bot}:\n      expertise: [eng]\n" for bot in bots)
        (self.root / "fleet.yaml").write_text(dedent(f"""\
            fleet:
              name: example
              manager: {bots[0]}
              service_prefix: com.test
              bots:
            """) + rows)

    def state(self, bot, observed, *, live=False):
        self.observed[bot] = observed
        (self.live.add if live else self.live.discard)(bot)

    def report(self):
        report = doctor.DoctorReport()
        doctor.check_services(self.fleet, self.paths, report)
        assert {check.name for check in report.checks} == {"services"}  # the name --json has today
        for command in commands(report):
            accepted(command)
        return report


def commands(report):
    return [found for check in report.checks for found in re.findall(r"`(claudlobby [^`]+)`", check.detail)]


def accepted(command):
    """The CLI takes this command as printed; an unknown verb or option ends in SystemExit."""
    if command == APPLY_SETTINGS:  # the launcher gives `host update apply` to the updater, not this parser
        return
    parser = argparse.ArgumentParser(prog="claudlobby")
    parser.add_argument("--fleet")
    register_subparsers(parser.add_subparsers(dest="cmd", required=True))
    return parser.parse_args(shlex.split(command)[1:])


def said(report):
    return "\n".join(f"{check.status}: {check.detail}" for check in report.checks)


def quiet(report):
    return not report.warnings and not report.failures


def test_every_bot_running_passes_with_no_command(tmp_path, monkeypatch):
    report = Estate(tmp_path, monkeypatch, "lead", "worker").report()
    assert quiet(report) and commands(report) == []
    assert "2 bot(s) observed enrolled and running" in said(report)


def test_a_bot_restarting_for_an_update_gets_no_command(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", _UNENROLLED)
    monkeypatch.setattr(planned_restart, "active", lambda bot_dir, root, **kw: {"reason": "an update"})
    report = estate.report()
    assert quiet(report) and commands(report) == []
    assert "restarting for an update" in said(report) and "worker" in said(report)


def test_what_cannot_be_read_says_not_known(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", (False, status._SVC_UNDETERMINED, None))
    report = estate.report()
    assert len(report.warnings) == 1 and not report.failures and commands(report) == []
    assert "unverified" in said(report) and "not known" in said(report) and "worker" in said(report)


def test_a_session_without_a_service_is_looked_at_first(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", _UNENROLLED, live=True)
    report = estate.report()
    assert report.warnings and not report.failures
    assert commands(report) == ["claudlobby --fleet example bot status worker"]


def test_a_bot_stopped_on_purpose_is_listed_and_not_a_fault(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch, "lead", "worker")
    record = write_stop(estate.bot_dir("worker"), by="operator", request_id="r1", reason="maintenance")
    estate.state("worker", _UNENROLLED)
    report = estate.report()
    assert quiet(report) and commands(report) == []
    assert f"worker (by operator since {record['stopped_at']}: maintenance)" in said(report)
    assert "1 bot(s) observed enrolled and running, 1 stopped on purpose" in said(report)


def test_a_damaged_stop_record_is_not_known(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    record_path(estate.bot_dir("worker")).write_text("{ damaged")
    estate.state("worker", _UNENROLLED)
    report = estate.report()
    assert report.warnings and commands(report) == ["claudlobby --fleet example bot status worker"]
    assert "not known" in said(report)


def test_a_bot_never_set_up_gets_the_command_that_sets_it_up(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", _UNENROLLED)
    report = estate.report()
    assert report.warnings and not report.failures
    assert commands(report) == ["claudlobby --fleet example bot start worker"]
    assert "not enrolled" in said(report)


def test_a_bot_whose_settings_file_is_gone_gets_the_update_that_writes_it(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    (estate.bot_dir("worker") / "bot.conf").unlink()
    estate.state("worker", _UNENROLLED)
    report = estate.report()
    assert commands(report) == ["claudlobby host update apply"]
    assert "bot.conf" in said(report)


@pytest.mark.parametrize("system, state, verdict, words", [
    ("Linux", "failed", None, "failed to start"),
    ("Linux", "activating", "looping", "failing to start"),
    ("Darwin", "activating", None, "launchd waits to try again"),
    ("Linux", "activating", "overdue", "longer than a start gets"),
])
def test_a_bot_that_cannot_start_gets_its_startup_log_and_no_start(tmp_path, monkeypatch, system, state,
                                                                  verdict, words):
    estate = Estate(tmp_path, monkeypatch, system=system)
    estate.verdict = verdict
    estate.state("worker", (False, state, True))
    report = estate.report()
    assert report.has_failures and words in said(report)
    assert commands(report) == ["claudlobby --fleet example bot logs worker"]
    (estate.bot_dir("worker") / "logs" / "startup.log").unlink()
    assert commands(estate.report()) == ["claudlobby --fleet example bot status worker"]


def test_a_start_still_in_progress_is_no_fault(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.verdict = "starting"
    estate.state("worker", (False, "activating", True))
    report = estate.report()
    assert quiet(report) and commands(report) == []
    assert "starting now" in said(report)


def test_a_start_nobody_can_judge_says_not_known(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.verdict = None
    estate.state("worker", (False, "activating", True))
    report = estate.report()
    assert report.warnings and "not known" in said(report)
    assert commands(report) == ["claudlobby --fleet example bot logs worker"]


@pytest.mark.parametrize("state, verb", [("inactive", "restart"), ("failed", "status")])
def test_a_service_down_beside_an_open_session_gets_restart_where_restart_takes_it(tmp_path, monkeypatch,
                                                                                    state, verb):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", (False, state, True), live=True)
    report = estate.report()
    assert report.has_failures and "enrolled but not running" in said(report)
    assert commands(report) == [f"claudlobby --fleet example bot {verb} worker"]


@pytest.mark.parametrize("live", [True, False])
def test_a_bot_being_stopped_is_no_fault_and_gets_no_command(tmp_path, monkeypatch, live):
    estate = Estate(tmp_path, monkeypatch)
    estate.state("worker", (False, "deactivating", True), live=live)
    report = estate.report()
    assert quiet(report) and commands(report) == []
    assert "stopping now: worker" in said(report)
    assert "0 bot(s) observed" in said(report)


def test_on_a_mac_a_launcher_with_no_session_yet_is_not_judged(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch, system="Darwin")
    estate.state("worker", _RUNNING)
    report = estate.report()
    assert report.warnings and not report.failures and "not known" in said(report)
    assert commands(report) == ["claudlobby --fleet example bot logs worker"]


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("tmux", 5), FileNotFoundError("tmux")],
                         ids=["no-answer-in-time", "no-tmux"])
@pytest.mark.parametrize("system, observed, verdict", [
    ("Linux", _RUNNING, "over"), ("Linux", _RUNNING, None), ("Linux", _RUNNING, "overdue"),
    ("Darwin", _ENDED, None),  # a Mac's job reads inactive while its bot runs
    ("Linux", _UNENROLLED, None),  # a session open without a service and "not enrolled" look the same
])
def test_a_look_that_tmux_did_not_answer_is_no_missing_session(tmp_path, monkeypatch, system, observed,
                                                               verdict, error):
    estate = Estate(tmp_path, monkeypatch, system=system)
    estate.verdict = verdict
    estate.state("worker", observed)

    def silent(argv, **kwargs):
        raise error

    monkeypatch.setattr(status, "_check_tmux_sessions", _LOOK)
    monkeypatch.setattr(supervision, "build_supervision_spec", lambda bot, fleet, paths:
                        SimpleNamespace(label="com.test.worker", environment={"TMUX_TMPDIR": "/tmp"}))
    monkeypatch.setattr(status.subprocess, "run", silent)
    report = estate.report()
    assert report.warnings and not report.failures and "not known" in said(report)
    assert commands(report) == []  # the bot may be at work: nothing here may name a stop


@pytest.mark.parametrize("system, observed, verdict, expected", [
    ("Linux", _ENDED, "over", [_START]),  # the unit is only stopped, and `bot start` takes it
    ("Linux", _RUNNING, "over", _STOP_THEN_START),
    ("Linux", _RUNNING, None, _STOP_THEN_START),  # nobody could ask the watchdogs
    ("Darwin", _ENDED, None, _STOP_THEN_START),
])
def test_an_enrolled_bot_with_no_session_gets_commands_that_are_accepted(tmp_path, monkeypatch, system,
                                                                         observed, verdict, expected):
    estate = Estate(tmp_path, monkeypatch, system=system)
    estate.verdict = verdict  # the start has settled: no session is coming
    estate.state("worker", observed)
    report = estate.report()
    assert report.has_failures and "enrolled but not running" in said(report)
    assert commands(report) == expected


def test_a_start_past_its_time_in_an_active_unit_gets_its_log_then_stop_and_start(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.verdict = "overdue"
    estate.state("worker", _RUNNING)
    report = estate.report()
    assert report.has_failures and "longer than a start gets" in said(report)
    assert commands(report) == ["claudlobby --fleet example bot logs worker", *_STOP_THEN_START]


def test_a_bot_written_in_by_hand_gets_the_door_that_adds_it(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    estate.declare("worker", "designer")
    report = estate.report()
    assert report.warnings and not report.failures
    assert "designer" in said(report) and "never added" in said(report) and "take it out" in said(report)
    assert "if anything else there changed" in said(report)
    assert "where FILE holds the new bot's name and settings" in said(report)
    assert commands(report) == [APPLY_SETTINGS, "claudlobby --fleet example bot add --config FILE"]


@pytest.mark.parametrize("record", [
    {"addition_scope": {"bot": {"fleet": "example", "name": "designer"}}},
    {"mission_edit": {"kind": "bot", "fleet": "example", "name": "designer"}}])
def test_a_bot_an_update_is_adding_now_is_not_called_never_added(tmp_path, monkeypatch, record):
    estate = Estate(tmp_path, monkeypatch)
    estate.declare("worker", "designer")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "update.json").write_text(json.dumps({"phase": "quiesce", **record}))
    assert quiet(estate.report())
    estate.declare("worker", "designer", "writer")
    assert "never added: writer" in said(estate.report())


def test_a_team_file_that_cannot_be_read_is_not_known(tmp_path, monkeypatch):
    estate = Estate(tmp_path, monkeypatch)
    (tmp_path / "fleet.yaml").write_text("fleet: [unclosed\n")
    report = estate.report()
    assert len(report.warnings) == 1 and "not known" in said(report) and "fleet.yaml" in said(report)


@pytest.mark.parametrize("added", [(), ("designer",)])
def test_the_changed_manifest_line_offers_no_update_that_would_refuse(tmp_path, monkeypatch, added):
    estate = Estate(tmp_path, monkeypatch)
    estate.declare("worker", *added)
    monkeypatch.setattr(composer, "read_manifest_provenance", lambda paths:
                        {"schema": composer.MANIFEST_PROVENANCE_SCHEMA, "composed_at": "2026-01-01T00:00:00Z"})
    monkeypatch.setattr(composer, "changed_manifest_inputs", lambda *args: ["fleet.yaml"])
    monkeypatch.setattr(composer, "manifest_change_attribution", lambda *args: "")
    report = doctor.DoctorReport()
    doctor.check_manifest_provenance(estate.fleet, estate.paths, report)
    check, = report.checks
    printed = commands(report)
    for command in printed:
        accepted(command)
    if added:
        assert printed == [APPLY_SETTINGS, "claudlobby --fleet example bot add --config FILE"]
        assert "designer" in check.detail and "take it out" in check.detail
        assert "if anything else there changed" in check.detail
    else:
        assert printed == ["claudlobby host update apply"]
        assert "apply it with `claudlobby host update apply`" in check.detail


def test_a_source_checkout_names_the_unenrolled_beside_the_down(tmp_path, monkeypatch):
    """The second list was dropped whenever the first had a name (#944)."""
    paths = SimpleNamespace(package=SimpleNamespace(installation=None), bot_runtime=lambda bot: tmp_path / bot)
    fleet = SimpleNamespace(service_prefix="t", bots={"down": object(), "new": object()})
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.delenv("FLEET_NAME", raising=False)

    def run(argv, **kw):
        enabled = argv == ["systemctl", "--user", "is-enabled", "t.down"]
        return SimpleNamespace(returncode=0 if enabled else 1, stdout="", stderr="")

    monkeypatch.setattr(doctor.subprocess, "run", run)  # tmux
    monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
    monkeypatch.setattr(Adapter, "_run", staticmethod(run))
    report = doctor.DoctorReport()
    doctor.check_services(fleet, paths, report)
    assert [(check.status, check.detail.split(": ")[-1]) for check in report.checks] == [
        ("fail", "down"), ("warn", "new")]


# The age of a start is read against /proc/uptime. A Mac has none, and an age that cannot be read
# leaves the state trusted; the doctor asks this question on Linux only.
_PAST_ITS_TIME = "overdue" if Path("/proc/uptime").exists() else "starting"


@pytest.mark.parametrize("state, restarts, long_ago, word", [
    ("activating", 2, False, "looping"), ("activating", 0, False, "starting"), ("active", 0, False, "over"),
    ("activating", 0, True, _PAST_ITS_TIME),
])
def test_the_start_verdict_is_the_one_the_watchdogs_use(tmp_path, monkeypatch, state, restarts, long_ago, word):
    """`svc_bot_start_loop` answers with `service_is_crash_looping`'s word, from the same unit facts."""
    sub = {"activating": "auto-restart", "active": "exited"}[state]
    # A start long ago, by systemd's own stamp. With no stamp the rule trusts the state: "starting".
    stamp = "InactiveExitTimestampMonotonic=1\\n" if long_ago else ""
    monkeypatch.setenv("KEEPALIVE_BOOT_GRACE_S", "0")
    unit = f"printf 'ActiveState={state}\\nSubState={sub}\\nNRestarts={restarts}\\n{stamp}'"
    for name, script in (("uname", "echo Linux"), ("systemctl", unit)):
        (tmp_path / name).write_text(f"#!/bin/sh\n{script}\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    result = Adapter().call("svc_bot_start_loop", "com.test.worker.service")
    assert (result.returncode, result.stdout.strip()) == (0, word)
    assert doctor._start_verdict(SimpleNamespace(package=Adapter().package), "com.test.worker") == word
