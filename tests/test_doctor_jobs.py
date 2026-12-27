"""`host doctor` names every timed job of a team that should run and does not (#1003, #839)."""

from __future__ import annotations

import argparse
import inspect
import platform
import re
import shlex
import time
from types import SimpleNamespace

import pytest

from claudlobby import active_config, doctor, failed_units, planned_restart, supervision_inventory
from claudlobby.commands._parsers import register_subparsers
from claudlobby.reference_hints import APPLY_SETTINGS
from claudlobby.standalone.supervision_inventory import OnePassAdapter

_UNIT = b"[Unit]\nDescription=a timed job\n"


class Jobs:
    """A team whose applied settings and scheduler each test states itself."""

    def __init__(self, root, monkeypatch, *on, off=(), system="Linux"):
        self.root, self.system = root, system
        self.generated, self.native = root / "generated", root / "native"
        self.states, self.failed, self.update = {}, [], {}
        self.unreadable = None
        self.issues, self.props, self.adapter = [], {}, None  # the inventory's objections; a unit's own properties
        on = on or ("keepalive", "fleet-pulse")
        self.rows = [row for name in on for row in self.rows_of(name, True)]
        self.rows += [row for name in off for row in self.rows_of(name, False)]
        # Neither a bot's unit, the computer's own, nor the template for a failed job is a team's timed job.
        self.rows += [self.row("com.test.worker.service", bot="worker", scope="bot"),
                      self.row("claudlobby-plane-daemon.service", fleet=None, scope="host"),
                      self.row("com.test.job-failed@.service")]
        self.paths = SimpleNamespace(package=SimpleNamespace(installation=object(), source_revision="0" * 40),
                                     root=root)
        self.fleet = SimpleNamespace(name="example", service_prefix="com.test", bots={"worker": object()})
        monkeypatch.setattr(platform, "system", lambda: system)
        monkeypatch.setattr(active_config, "read_current_config", self.snapshot)
        monkeypatch.setattr(supervision_inventory, "collect_enrollment", self.collect)
        monkeypatch.setattr(supervision_inventory.Adapter, "catalog", lambda adapter: "")
        monkeypatch.setattr(failed_units, "read_failed_units", lambda root, **kwargs: {"units": list(self.failed)})
        monkeypatch.setattr(planned_restart, "_running_update", lambda root: dict(self.update))

    def row(self, unit, *, fleet="example", bot=None, scope="fleet", enroll=True, service=None):
        return {"source": str(self.generated / unit), "scope": scope, "working_directory": str(self.root),
                "environment": {}, "fleet": fleet, "bot": bot, "service": service, "enroll": enroll,
                "platform": self.system}

    def rows_of(self, name, enroll):
        stem = f"com.test.{name}"
        if self.system == "Darwin":
            return [self.row(f"{stem}.plist", enroll=enroll)]
        return [self.row(f"{stem}.service", enroll=enroll),
                self.row(f"{stem}.timer", enroll=enroll, service=f"{stem}.service")]

    def snapshot(self, root, **kwargs):
        directory = str(self.native)
        domain = "gui/501" if self.system == "Darwin" else "user"
        return {"units": self.rows,
                "supervision": {"manager": self.system, "domain": domain, "directory": directory}}

    def collect(self, root, declarations, **kwargs):
        if self.unreadable:
            raise self.unreadable
        self.adapter = kwargs.get("adapter")
        units = [self.unit(declaration) for declaration in declarations
                 if declaration.source.name in kwargs["only_names"]]
        return SimpleNamespace(manager=self.system, units=tuple(units), issues=tuple(self.issues))

    def unit(self, declaration):
        name = declaration.source.name
        stem, timer = name.rsplit(".", 1)[0], name.endswith(".timer")
        state = self.states.get(stem.removeprefix("com.test."), "running")
        installed = (SimpleNamespace(path=str(self.native / name), content=_UNIT),)
        if self.system == "Darwin":
            props = {"LoadState": "loaded", "ActiveState": "inactive", "UnitFileState": "unchanged",
                     "EnabledState": "enabled"}
            if state == "off":
                props.update(LoadState="unloaded", EnabledState="disabled")
            if state in {"unloaded", "missing"}:
                props.update(LoadState="unloaded")
        else:
            props = {"LoadState": "loaded", "ActiveState": "active" if timer else "inactive",
                     "UnitFileState": "enabled" if timer else "static"}
            if state == "off" and timer:
                props.update(ActiveState="inactive", UnitFileState="disabled")
            if state == "missing":
                props = {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": ""}
            if state in {"masked", "masked_for_good"}:
                props = {"LoadState": "masked", "ActiveState": "inactive",
                         "UnitFileState": "masked-runtime" if state == "masked" else "masked"}
        if state in {"missing", "masked"}:
            installed = ()
        props.update(self.props.get(name, {}))
        if state == "differs" and timer:
            installed = (SimpleNamespace(path=str(self.native / name), content=_UNIT + b"# by hand\n"),)
        return SimpleNamespace(declaration=declaration, target=f"gui/501/{stem}" if self.system == "Darwin" else name,
                               generated=SimpleNamespace(content=_UNIT), installed=installed,
                               properties=tuple(sorted(props.items())))

    def report(self):
        report = doctor.DoctorReport()
        doctor.check_jobs(self.fleet, self.paths, report)
        assert {check.name for check in report.checks} <= {"jobs"}
        for command in re.findall(r"`(claudlobby [^`]+)`", said(report)):
            accepted(command)
        return report


def accepted(command):
    """The CLI takes this command as printed; an unknown verb or option ends in SystemExit."""
    if command.startswith("claudlobby host update "):  # the launcher gives these to the updater, not this parser
        assert command in {APPLY_SETTINGS, "claudlobby host update status"}
        return
    parser = argparse.ArgumentParser(prog="claudlobby")
    parser.add_argument("--fleet")
    register_subparsers(parser.add_subparsers(dest="cmd", required=True))
    parser.parse_args(shlex.split(command)[1:])


def said(report):
    return "\n".join(f"{check.status}: {check.detail}" for check in report.checks)


def warned(report):
    return "\n".join(check.detail for check in report.checks if check.status != "pass")


def passed(report):
    return "\n".join(check.detail for check in report.checks if check.status == "pass")


def test_all_scheduled_is_one_pass_line_with_what_is_off(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch, "keepalive", "fleet-pulse", off=("weekly-worker-restart",))
    report = jobs.report()
    assert warned(report) == ""
    assert passed(report).startswith("2 timed job(s) scheduled; off in the settings: ")
    assert "weekly-worker-restart" in passed(report)
    assert "keepalive" not in passed(report) and "fleet-pulse" not in passed(report)


def test_a_team_that_chose_to_have_no_watchdog_is_still_shown_without_one(tmp_path, monkeypatch):
    """`system_defaults: false` composes no unit at all, so the shipped names are what tells it (#1003)."""
    jobs = Jobs(tmp_path, monkeypatch, "custom")
    jobs.rows = [row for row in jobs.rows if "custom" not in row["source"]]
    line = passed(jobs.report())
    assert line.startswith("0 timed job(s) scheduled; off in the settings: ")
    assert "keepalive" in line and "fleet-pulse" in line


def test_a_job_that_was_never_installed_says_off_apply_on_apply(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "missing", "fleet-pulse": "missing"}
    report = jobs.report()
    line = warned(report)
    assert "not scheduled: fleet-pulse, keepalive" in line
    assert line.count(f"`{APPLY_SETTINGS}`") == 2
    assert "turn it off in fleet.yaml (`defaults.jobs.NAME.enroll: false`)" in line
    assert "turn it on again" in line
    assert passed(report).startswith("off in the settings: ")


@pytest.mark.parametrize("name, setting", [
    ("code-audit-sweep", "`fleet.sweep.enabled: false`"),
    ("briefing-morning", "take its slot out of the bot's `briefing`"),
])
def test_the_sweep_and_a_briefing_are_turned_off_by_their_own_setting(tmp_path, monkeypatch, name, setting):
    jobs = Jobs(tmp_path, monkeypatch, name)
    jobs.states = {name: "missing"}
    line = warned(jobs.report())
    assert f"not scheduled: {name}" in line and setting in line
    assert "defaults.jobs" not in line


def test_a_job_switched_off_on_this_computer_gets_the_command_that_turns_it_on(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "off"}
    report = jobs.report()
    assert "switched off on this computer: keepalive (`systemctl --user enable --now com.test.keepalive.timer`)" \
        in warned(report)
    assert passed(report).startswith("1 timed job(s) scheduled")


def test_on_a_mac_a_disabled_job_is_enabled_from_the_next_login(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch, system="Darwin")
    jobs.states = {"keepalive": "off"}
    line = warned(jobs.report())
    assert "`launchctl enable gui/501/com.test.keepalive`" in line and "next login" in line


def test_on_a_mac_an_installed_job_that_launchd_has_not_loaded_is_loaded(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch, system="Darwin")
    jobs.states = {"keepalive": "unloaded"}
    line = warned(jobs.report())
    assert f"`launchctl bootstrap gui/501 {jobs.native / 'com.test.keepalive.plist'}`" in line


def test_a_runtime_mask_with_no_update_open_is_lifted_by_off_and_on(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "masked"}
    line = warned(jobs.report())
    assert "paused by a runtime mask: keepalive" in line
    assert line.count(f"`{APPLY_SETTINGS}`") == 2
    assert "not scheduled" not in line


def test_a_mask_made_for_good_is_removed_first(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "masked_for_good"}
    line = warned(jobs.report())
    assert "`systemctl --user unmask com.test.keepalive.service com.test.keepalive.timer`" in line
    assert "then turn it off" in line


def test_a_file_that_differs_is_shown_beside_the_generated_one_and_never_copied(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "differs"}
    report = jobs.report()
    line = warned(report)
    unit = "com.test.keepalive.timer"
    assert f"`diff {jobs.native / unit} {jobs.generated / unit}`" in line
    assert "a person decides which is right" in line and "refuses" in line
    assert "cp " not in line and "copy" not in line
    assert passed(report).startswith("1 timed job(s) scheduled")


_NO_BYTES = "loaded consumer lacks installed source bytes"


@pytest.mark.parametrize("failed_run", [False, True])
def test_a_job_whose_file_is_gone_while_systemd_still_has_it_is_not_judged_and_gets_the_way_out(
        tmp_path, monkeypatch, failed_run):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "missing"}
    jobs.issues = [f"com.test.keepalive.timer: {_NO_BYTES}"]
    if failed_run:
        jobs.props["com.test.keepalive.service"] = {"ActiveState": "failed"}
    line = warned(jobs.report())
    reset = "`systemctl --user reset-failed com.test.keepalive.service`, " if failed_run else ""
    assert line == ("timed job(s) not judged: keepalive (its file is gone while systemd still has it: "
                    f"`systemctl --user stop com.test.keepalive.timer`, {reset}"
                    "`systemctl --user daemon-reload`, then run the doctor again)")


def test_a_runtime_mask_that_the_inventory_objects_to_is_not_judged(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "masked"}
    jobs.issues = ["com.test.keepalive.service: processes are still running"]
    assert warned(jobs.report()) == "timed job(s) not judged: keepalive (processes are still running)"


def test_a_scheduled_job_that_the_inventory_objects_to_is_not_counted_and_says_why(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.issues = ["com.test.keepalive.service: loaded ownership is unknown"]
    report = jobs.report()
    assert warned(report) == "timed job(s) not judged: keepalive (loaded ownership is unknown)"
    assert passed(report).startswith("1 timed job(s) scheduled")


def failed_unit(name):
    return {"unit": name, "surface": "systemd", "scope": "fleet", "fleet": "example", "state": "failed",
            "template": None, "detail": ""}


def test_a_switched_off_job_whose_last_run_failed_gets_both_facts(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "off"}
    jobs.failed = [failed_unit("com.test.keepalive.service")]
    line = warned(jobs.report())
    assert "last run failed: keepalive" in line and "switched off on this computer: keepalive" in line


def test_a_failed_timer_is_named_by_its_failure_alone(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "off"}
    jobs.failed = [failed_unit("com.test.keepalive.timer")]
    assert warned(jobs.report()) == ("timed job(s) whose last run failed: keepalive "
                                     "(`claudlobby host supervision failed`)")


def open_record(jobs, name, **intent):
    """An update that has stopped the bots, with what it saw of this job's units before it began."""
    jobs.update = {"request_id": "r", "phase": "quiesce", "consumers": {
        row["source"]: {"intent": {"declaration": {"source": row["source"]}, "installed": [], **intent}}
        for row in jobs.rows_of(name, True)}}


@pytest.mark.parametrize("state, before, words", [
    ("missing", {}, "not scheduled: keepalive"),
    ("masked", {"preserved_mask": {"installed_path": "x"}}, "paused by a runtime mask: keepalive"),
])
def test_a_job_that_was_gone_before_the_update_began_is_still_warned(tmp_path, monkeypatch, state, before, words):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": state}
    open_record(jobs, "keepalive", **before)
    report = jobs.report()
    assert words in warned(report)
    assert "paused for an update" not in passed(report)


@pytest.mark.parametrize("before", [{"installed": [{"path": "x"}]}, {"kind": "added"}])
def test_a_job_the_update_took_away_or_is_adding_is_paused(tmp_path, monkeypatch, before):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "missing"}
    open_record(jobs, "keepalive", **before)
    report = jobs.report()
    assert warned(report) == ""
    assert "paused for an update: keepalive" in passed(report)


def test_a_job_the_open_update_parked_stays_paused_whatever_the_inventory_says_of_it(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "missing"}
    jobs.issues = [f"com.test.keepalive.timer: {_NO_BYTES}"]
    open_record(jobs, "keepalive", installed=[{"path": "x"}])
    report = jobs.report()
    assert warned(report) == "" and "systemctl" not in said(report)
    assert "paused for an update: keepalive" in passed(report)


def test_the_scheduler_is_read_in_a_few_processes(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.report()
    assert isinstance(jobs.adapter, OnePassAdapter)


@pytest.mark.parametrize("state", ["missing", "masked", "differs"])
def test_while_an_update_is_open_its_pauses_are_one_pass_line(tmp_path, monkeypatch, state):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": state}
    jobs.update = {"request_id": "r", "phase": "quiesce"}
    report = jobs.report()
    assert warned(report) == ""
    assert "paused for an update: keepalive (`claudlobby host update status`)" in passed(report)


def test_on_a_mac_a_job_the_open_update_unloaded_is_paused(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch, system="Darwin")
    jobs.states = {"keepalive": "unloaded"}
    jobs.update = {"request_id": "r", "phase": "quiesce"}
    report = jobs.report()
    assert warned(report) == ""
    assert "paused for an update: keepalive (`claudlobby host update status`)" in passed(report)


@pytest.mark.parametrize("state", ["off", "masked_for_good"])
def test_what_no_update_does_is_still_warned_while_one_is_open(tmp_path, monkeypatch, state):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": state}
    jobs.update = {"request_id": "r", "phase": "quiesce"}
    report = jobs.report()
    assert "keepalive" in warned(report)
    assert "paused for an update" not in passed(report)


def test_a_failed_last_run_is_named_with_the_command_that_shows_it(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.failed = [{"unit": "com.test.keepalive.service", "surface": "systemd", "scope": "fleet", "fleet": "example",
                    "state": "failed", "template": None, "detail": ""},
                   {"unit": "com.other.fleet-pulse.service", "surface": "systemd", "scope": "fleet", "fleet": "other",
                    "state": "failed", "template": None, "detail": ""}]
    line = warned(jobs.report())
    assert line == "timed job(s) whose last run failed: keepalive (`claudlobby host supervision failed`)"


def test_a_scheduler_that_cannot_be_read_is_not_known_and_what_is_off_still_shows(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch, off=("weekly-worker-restart",))
    jobs.unreadable = supervision_inventory.InventoryError("no user bus")
    report = jobs.report()
    assert "whether 2 timed job(s) are scheduled is not known" in warned(report)
    assert "scheduled;" not in passed(report) and "weekly-worker-restart" in passed(report)


def test_settings_that_cannot_be_read_are_not_known(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)

    def refuse(root, **kwargs):
        raise ValueError("no current configuration")

    monkeypatch.setattr(active_config, "read_current_config", refuse)
    report = jobs.report()
    assert [check.status for check in report.checks] == ["warn"]
    assert "not known" in warned(report)


def test_a_source_checkout_has_no_jobs_line(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.paths.package.installation = None
    assert jobs.report().checks == []


def test_the_doctor_asks_about_the_jobs():
    assert "check_jobs(fleet, paths, report)" in inspect.getsource(doctor.run_doctor)
    assert "check_update(paths, report)" in inspect.getsource(doctor.run_doctor)


@pytest.mark.parametrize("state", [{"keepalive": "missing", "fleet-pulse": "missing"},
                                   {"keepalive": "off", "fleet-pulse": "masked"}])
def test_a_count_of_no_jobs_is_no_pass_when_some_should_run(tmp_path, monkeypatch, state):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = state
    report = jobs.report()
    assert "0 timed job(s)" not in passed(report)
    assert passed(report).startswith("off in the settings: ")


def open_update(jobs, *, began_ago=None, phase="quiesce"):
    record = {"request_id": "r", "phase": phase}
    if began_ago is not None:
        record["coverage"] = {"request_id": "r", "fenced": {"at": int(time.time()) - began_ago}}
    jobs.update = record


def update_lines(jobs):
    report = doctor.DoctorReport()
    doctor.check_update(jobs.paths, report)
    assert {check.name for check in report.checks} <= {"update"}
    for command in re.findall(r"`(claudlobby [^`]+)`", said(report)):
        accepted(command)
    return [(check.status, check.detail) for check in report.checks]


@pytest.mark.parametrize("ago, status, words", [(3500, "pass", "is under way"), (3700, "warn", "has not finished")])
def test_an_open_update_is_information_for_an_hour_and_then_a_warning(tmp_path, monkeypatch, ago, status, words):
    jobs = Jobs(tmp_path, monkeypatch)
    open_update(jobs, began_ago=ago)
    (got, detail), = update_lines(jobs)
    assert got == status
    assert re.fullmatch(rf"an update that began at \d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\dZ {words}: "
                        r"`claudlobby host update status`", detail)


def test_an_open_update_with_no_start_on_record_says_so(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    open_update(jobs)
    (got, detail), = update_lines(jobs)
    assert got == "warn" and "since when is not on record" in detail


def test_an_update_that_has_not_begun_to_stop_the_bots_is_no_warning(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    open_update(jobs, phase="prepare")
    (got, detail), = update_lines(jobs)
    assert got == "pass" and "has not begun to stop the bots" in detail


def test_no_open_update_no_line(tmp_path, monkeypatch):
    assert update_lines(Jobs(tmp_path, monkeypatch)) == []


def test_a_mask_while_an_update_has_stopped_nothing_is_still_warned(tmp_path, monkeypatch):
    jobs = Jobs(tmp_path, monkeypatch)
    jobs.states = {"keepalive": "masked"}
    open_update(jobs, phase="prepare")
    report = jobs.report()
    assert "keepalive" in warned(report) and "paused for an update" not in passed(report)
