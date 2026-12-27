"""Which timed jobs ran when they were planned, and which the computer missed (#1597). Made-up data only."""

from __future__ import annotations

import argparse
import inspect
import os
import plistlib
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from claudlobby import active_config, composer, context, doctor, host_boot_record, job_runs
from claudlobby.commands import host_jobs
from claudlobby.standalone.supervision_inventory import Adapter
from claudlobby.standalone.supervisor_systemd import Systemd
from claudlobby.commands._parsers import register_subparsers

UTC = timezone.utc
AHEAD = timezone(timedelta(hours=2))


def at(day, hour=0, minute=0, second=0):
    return datetime(2031, 3, day, hour, minute, second, tzinfo=UTC)


def timer(*lines):
    return "\n".join(["[Unit]", "Description=made up", "", "[Timer]", *lines, ""])


DAILY = job_runs.Schedule("daily", None, 5, 0, 0, 0)
P = at(10, 5)  # the planned run the judged cases are about
NOW = at(10, 12)


# -- what a timer file says ---------------------------------------------------

@pytest.mark.parametrize("lines, expected", [
    (("OnCalendar=*-*-* 05:15:00", "AccuracySec=60", "Persistent=true", "RandomizedDelaySec=600"),
     job_runs.Schedule("daily", None, 5, 15, 0, 600)),
    (("OnCalendar=Sat *-*-* 07:00:00",), job_runs.Schedule("weekly", 5, 7, 0, 0, 0)),
    (("OnCalendar=*-*-* 03:30",), job_runs.Schedule("daily", None, 3, 30, 0, 0)),
    (("OnActiveSec=300", "OnUnitActiveSec=300"), job_runs.Schedule("interval")),
    (("OnCalendar=*-*-* *:01/5:14 UTC",), job_runs.Schedule("interval")),
    (("# Anchored to the clock at this unit's own second on the host.", "OnCalendar=*-*-* 00:03:14 UTC"),
     job_runs.Schedule("interval")),
    (("OnCalendar=*-*-* 05:00:00 UTC",), job_runs.Schedule("daily", None, 5, 0, 0, 0, utc=True)),
    (("OnCalendar=*-*-* 05:00:00", "OnCalendar=*-*-* 17:00:00"), None),
    (("OnCalendar=Mon..Fri *-*-* 05:00:00",), None),
    (("OnCalendar=*-*-* 05:00:00", "RandomizedDelaySec=1h"), None),
    ((), None),
])
def test_a_systemd_timer_is_read(lines, expected):
    assert job_runs.systemd_schedule(timer(*lines)) == expected


@pytest.mark.parametrize("body, expected", [
    ({"StartCalendarInterval": {"Hour": 5, "Minute": 15}}, job_runs.Schedule("daily", None, 5, 15, 0, 0)),
    ({"StartCalendarInterval": {"Weekday": 0, "Hour": 4, "Minute": 30}}, job_runs.Schedule("weekly", 6, 4, 30, 0, 0)),
    ({"StartCalendarInterval": {"Weekday": 6, "Hour": 7, "Minute": 0}}, job_runs.Schedule("weekly", 5, 7, 0, 0, 0)),
    ({"StartInterval": 300}, job_runs.Schedule("interval")),
    ({"StartCalendarInterval": [{"Hour": 1}]}, None),
    ({"KeepAlive": True}, job_runs.NOT_TIMED),
])
def test_a_launchd_file_is_read(body, expected):
    assert job_runs.launchd_schedule(plistlib.dumps({"Label": "made-up", **body})) == expected


def test_the_planned_time_is_the_newest_one_whose_latest_start_is_past():
    delayed = job_runs.Schedule("daily", None, 5, 0, 0, 600)
    assert job_runs.planned(delayed, at(10, 5, 24), UTC) == at(9, 5)  # 10 minutes of delay, 15 of slack
    assert job_runs.planned(delayed, at(10, 5, 25), UTC) == at(10, 5)
    weekly = job_runs.Schedule("weekly", 5, 7, 0, 0, 0)  # 2031-03-08 is a Saturday
    assert job_runs.planned(weekly, NOW, UTC) == at(8, 7)


def test_a_timer_without_a_time_zone_runs_on_the_computers_clock():
    assert job_runs.planned(DAILY, NOW, AHEAD) == at(10, 3)
    assert job_runs.planned(job_runs.Schedule("daily", None, 5, utc=True), NOW, AHEAD) == at(10, 5)


def test_a_time_the_clock_skips_is_no_planned_run():
    berlin = ZoneInfo("Europe/Berlin")  # 2031: 02:00 to 03:00 is skipped on 03-30 and comes twice on 10-26
    daily, weekly = job_runs.Schedule("daily", None, 2, 30), job_runs.Schedule("weekly", 6, 2, 30)

    def newest(schedule, month, day):
        return job_runs.planned(schedule, datetime(2031, month, day, 12, tzinfo=UTC), berlin)

    assert newest(daily, 3, 30) == datetime(2031, 3, 29, 2, 30, tzinfo=berlin)
    assert newest(weekly, 4, 5) == datetime(2031, 3, 23, 2, 30, tzinfo=berlin)  # the Sunday before the skipped one
    assert newest(daily, 10, 26) == datetime(2031, 10, 26, 2, 30, tzinfo=berlin)  # twice is not skipped


def test_the_random_delay_counts_in_full_over_the_hour_the_clock_skips():
    berlin = ZoneInfo("Europe/Berlin")
    schedule = job_runs.Schedule("daily", None, 1, 55, delay=3600)
    judged = datetime(2031, 3, 30, 0, 55, tzinfo=UTC) + timedelta(hours=1) + job_runs.GRACE  # 01:55 is 00:55 UTC
    before = job_runs.planned(schedule, judged - timedelta(minutes=1), berlin)
    assert before == datetime(2031, 3, 29, 1, 55, tzinfo=berlin), "the run can still come"
    assert job_runs.planned(schedule, judged, berlin) == datetime(2031, 3, 30, 1, 55, tzinfo=berlin)


def test_the_mark_of_the_composers_own_interval_form_is_the_one_it_writes():
    assert job_runs.ANCHORED in inspect.getsource(composer)


# -- the verdict on one job ---------------------------------------------------

OFF_AT_P = [(at(10, 1), at(10, 9))]


def judged(*, on=True, written=at(1), offs=(), linux=True, **seen):
    seen.setdefault("timer_since", at(2))
    return job_runs.judge(DAILY, P, job_runs.Seen(**seen), on=on, written=written, offs=list(offs), linux=linux)


@pytest.mark.parametrize("given, state, why", [
    (dict(on=False, started=at(10, 5)), "off", "settings"),
    (dict(running_since=at(10, 5, 1), started=at(10, 5, 1)), "running", ""),
    (dict(started=at(10, 5, 0, 2), result="success"), "ran", ""),
    (dict(started=at(10, 11), result="success"), "ran", ""),  # however late
    (dict(started=at(10, 9, 2), result="success", offs=OFF_AT_P), "caught up", "computer off"),
    (dict(started=at(9, 5), result="success", offs=OFF_AT_P), "missed", "computer off"),
    (dict(offs=OFF_AT_P, timer_since=at(10, 9)), "missed", "computer off"),
    (dict(started=at(9, 5), result="success"), "missed", "was on"),
    (dict(timer_since=at(10, 9)), "not known", "no run since the planned time"),
    (dict(started=at(9, 5), result="success", timer_since=at(10, 9)), "not known",
     "no run since the planned time"),
    (dict(written=at(10, 6)), "not known", "written after"),
    (dict(written=at(10, 6), offs=OFF_AT_P), "not known", "written after"),
    (dict(result="start-limit-hit"), "not known", "last start failed"),
    (dict(linux=False), "not known", "last run"),
    (dict(linux=False, offs=OFF_AT_P), "missed", "computer off"),
])
def test_one_jobs_verdict(given, state, why):
    verdict = judged(**given)
    assert verdict.state == state
    assert why in verdict.why


@pytest.mark.parametrize("held_at", [at(10, 11), None])
def test_a_held_start_after_an_update_never_reads_as_run_when_the_planned_run_never_came(held_at):
    # The computer was off at 05:00, then an update started the timer: systemd skipped the service and dropped
    # its start time. Nothing says the planned run happened, so the row must not say it did, and it says why.
    for offs in ((), OFF_AT_P):
        verdict = judged(result="exec-condition", inactive_since=held_at, timer_since=at(10, 11), offs=offs)
        assert verdict.state == "not known"
        assert "held at the last start" in verdict.why


def test_a_planned_run_after_the_held_start_is_judged_again():
    assert judged(result="exec-condition", inactive_since=at(9, 20)).state == "missed"


def test_a_start_is_off_stretches_only_where_the_record_can_say_so():
    boot = {"started_at": "2031-03-10T09:00:00Z", "last_wrote": "2031-03-10T01:00:00Z", "clock": "confirmed",
            "ended": "clean", "last_wrote_by": "journal", "boots_between": 0}
    assert job_runs.off_stretches([boot], linux=True) == [(at(10, 1), at(10, 9))]
    # The computer can have gone on for a while after the last thing on record of it.
    for later in ({"last_wrote_by": "health check"}, {"ended": "not clean"}, {"ended": "not known"},
                  {"ended": "not clean", "last_wrote_by": "health check"}):
        assert job_runs.off_stretches([{**boot, **later}], linux=True) == [(at(10, 2), at(10, 9))], later
    assert job_runs.off_stretches([{**boot, "clock": "unconfirmed"}], linux=True) == []
    assert job_runs.off_stretches([{**boot, "boots_between": 1}], linux=True) == []
    unknown = {k: v for k, v in boot.items() if k != "boots_between"}
    assert job_runs.off_stretches([unknown], linux=True) == []  # a start between may not be on record
    assert job_runs.off_stretches([unknown], linux=False) == [(at(10, 1), at(10, 9))]  # a Mac cannot tell
    assert job_runs.off_stretches([{**boot, "last_wrote": None}], linux=True) == []


# -- what the service manager says -------------------------------------------

SHOWN = """Id=claudlobby-night.service
ActiveState=inactive
Result=success
ExecMainStartTimestamp=Mon 2031-03-10 05:00:02 UTC
InactiveEnterTimestamp=Mon 2031-03-10 05:00:09 UTC

Id=claudlobby-night.timer
ActiveState=active
ActiveEnterTimestamp=Sun 2031-03-02 10:00:00 UTC
"""


def test_systemds_answer_becomes_what_was_seen():
    seen = job_runs.seen(job_runs.parse_show(SHOWN), "claudlobby-night")
    assert seen == job_runs.Seen(started=at(10, 5, 0, 2), result="success", inactive_since=at(10, 5, 0, 9),
                                 timer_since=at(2, 10))


def test_an_answer_that_cannot_be_read_is_an_error_not_a_missing_run():
    with pytest.raises(job_runs.JobReadError):
        job_runs.seen(job_runs.parse_show(SHOWN.replace("05:00:02 UTC", "05:00:02 CET")), "claudlobby-night")
    with pytest.raises(job_runs.JobReadError):
        job_runs.seen(job_runs.parse_show(SHOWN), "claudlobby-other")


# -- the applied jobs, joined -------------------------------------------------

class Computer:
    """Applied settings, installed unit files and a scheduler, each stated by the test."""

    def __init__(self, root, monkeypatch, system="Linux"):
        self.root, self.system = root, system
        self.generated, self.native = root / "generated", root / "native"
        self.generated.mkdir()
        self.native.mkdir()
        self.rows, self.answers, self.boots, self.asked = [], [], [], []
        monkeypatch.setattr(active_config, "read_current_config", self.snapshot)
        monkeypatch.setattr(host_boot_record, "read_boots", lambda root: list(self.boots))
        if system == "Linux":
            monkeypatch.setattr("claudlobby.standalone.supervisor.select", Systemd)
        monkeypatch.setattr(Adapter, "_run", staticmethod(self.show))
        self.returncode = 0
        monkeypatch.setattr(job_runs, "local_zone", lambda: UTC)
        self.package = SimpleNamespace(installation=object(), source_revision="0" * 40)

    def job(self, stem, lines, *, fleet=None, on=True, installed=True, written=at(1)):
        for suffix, text in (("service", "[Service]\n"), ("timer", timer(*lines))):
            unit = f"{stem}.{suffix}"
            (self.generated / unit).write_text(text)
            if installed:
                (self.native / unit).write_text(text)
                os.utime(self.native / unit, (written.timestamp(), written.timestamp()))
            self.rows.append({"source": str(self.generated / unit), "scope": "fleet" if fleet else "host",
                              "fleet": fleet, "bot": None, "enroll": on, "platform": self.system})

    def ran(self, stem, when=None, result="success", timer_since=at(2)):
        stamp = f"{when:%a %Y-%m-%d %H:%M:%S} UTC" if when else ""
        self.answers.append(f"Id={stem}.service\nActiveState=inactive\nResult={result}\n"
                            f"ExecMainStartTimestamp={stamp}\nInactiveEnterTimestamp={stamp}\n\n"
                            f"Id={stem}.timer\nActiveState=active\n"
                            f"ActiveEnterTimestamp={timer_since:%a %Y-%m-%d %H:%M:%S} UTC\n")

    def snapshot(self, root, **kwargs):
        return {"units": self.rows, "supervision": {"manager": self.system, "directory": str(self.native)}}

    def show(self, argv, *, env, **kwargs):
        assert argv[:3] == ["systemctl", "--user", "show"]
        assert argv[3] == "--property=Id,ActiveState,Result,ExecMainStartTimestamp,InactiveEnterTimestamp,ActiveEnterTimestamp"
        assert env["TZ"] == "UTC" and env["LC_ALL"] == "C"
        self.asked.append(argv[4:])
        return subprocess.CompletedProcess(argv, self.returncode, "\n".join(self.answers), "")

    def survey(self, fleet="example"):
        return job_runs.survey(self.root, self.package, fleet, now=NOW)


def test_the_computers_jobs_and_the_teams_are_judged_with_one_question(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00", "Persistent=true"))
    computer.job("com.test.data-sweep", ("OnCalendar=*-*-* 03:30:00",), fleet="example")
    computer.job("com.test.keepalive", ("OnActiveSec=60", "OnUnitActiveSec=60"), fleet="example")
    computer.job("com.test.creds-check", ("OnCalendar=*-*-* 04:00:00",), fleet="example", on=False, installed=False)
    computer.job("com.other.data-sweep", ("OnCalendar=*-*-* 03:30:00",), fleet="other")
    computer.ran("claudlobby-plane-prune", at(10, 5, 0, 2))
    computer.ran("com.test.data-sweep", at(9, 3, 30))
    computer.ran("com.test.keepalive", at(10, 11, 59))
    survey = computer.survey()
    states = {job.name: job.verdict.state for job in survey.jobs}
    assert states == {"plane-prune": "ran", "data-sweep": "missed", "keepalive": "interval", "creds-check": "off"}
    assert survey.issues == ()
    assert len(computer.asked) == 1
    assert "com.other.data-sweep.service" not in computer.asked[0]


def test_every_team_is_judged_when_none_is_selected(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    for fleet in ("example", "other"):
        computer.job(f"com.{fleet}.data-sweep", ("OnCalendar=*-*-* 03:30:00",), fleet=fleet)
        computer.ran(f"com.{fleet}.data-sweep", at(10, 3, 30))
    assert [(job.name, job.fleet) for job in computer.survey(None).jobs] == [("data-sweep", "example"),
                                                                             ("data-sweep", "other")]


def test_a_job_that_should_be_on_and_has_no_installed_file_is_not_known(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",), installed=False)
    job, = computer.survey().jobs
    assert job.verdict.state == "not known" and "not installed" in job.verdict.why


def test_a_boot_record_that_cannot_be_read_is_said_and_nothing_is_called_missed_for_it(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", timer_since=at(10, 9))

    def refuse(root):
        raise host_boot_record.BootRecordError("made up")

    monkeypatch.setattr(host_boot_record, "read_boots", refuse)
    survey = computer.survey()
    assert survey.jobs[0].verdict.state == "not known"
    assert any("record of starts" in issue for issue in survey.issues)


def test_a_scheduler_that_cannot_be_read_is_said_and_every_row_is_not_known(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))

    computer.returncode = 1
    survey = computer.survey()
    assert [job.verdict.state for job in survey.jobs] == ["not known"]
    assert any("scheduler" in issue for issue in survey.issues)


def test_a_mac_asks_no_scheduler_and_calls_no_run_missed_for_a_time_it_was_off(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch, system="Darwin")
    body = plistlib.dumps({"Label": "com.test.data-sweep", "StartCalendarInterval": {"Hour": 3, "Minute": 30}})
    for folder in (computer.generated, computer.native):
        (folder / "com.test.data-sweep.plist").write_bytes(body)
    os.utime(computer.native / "com.test.data-sweep.plist", (at(1).timestamp(), at(1).timestamp()))
    computer.rows.append({"source": str(computer.generated / "com.test.data-sweep.plist"), "scope": "fleet",
                          "fleet": "example", "bot": None, "enroll": True, "platform": "Darwin"})
    computer.boots = mac_rows(tmp_path / "record")
    newest = computer.boots[0]
    assert (newest["ended"], newest["last_wrote_by"], newest["clock"]) == ("clean", "health check", "not confirmed")
    job, = computer.survey().jobs
    # The computer was off at 03:30, but a Mac's clock is never confirmed, so no time off is taken from it.
    assert job.verdict.state == "not known" and computer.asked == []


def mac_rows(root):
    """The rows a Mac's own passes write around a time off: a pass at 23:00, the next start at 09:00."""
    rows = []
    last = "".join(f"{kind:<41}Mon Mar 10 09:00\n" for kind in ("reboot time", "shutdown time", "reboot time"))
    for boot, started, now in (("before", at(9, 8), at(9, 23)), ("after", at(10, 9), at(10, 9, 1))):
        answers = {"kern.bootsessionuuid": boot, "kern.boottime": f"{{ sec = {int(started.timestamp())}, usec = 0 }}\n",
                   "reboot": last}
        probe = host_boot_record.MacBoot(run=lambda argv: answers.get(argv[-2 if argv[-1] == "shutdown" else -1]),
                                         clock=now.timestamp)
        host_boot_record.tick(root, probe, record=lambda request: rows.append(request["payload"]["data"]["data"]),
                              now=now.timestamp())
    return rows[::-1]  # newest first, as the record is read


@pytest.mark.parametrize("body", [
    lambda good: good[:60],  # cut off
    lambda good: plistlib.dumps({"StartCalendarInterval": {"Hour": "3", "Minute": 30}}),
    lambda good: plistlib.dumps({"StartCalendarInterval": {"Hour": 25, "Minute": 30}}),
])
def test_a_bad_launchd_file_costs_its_own_row_only(tmp_path, monkeypatch, body):
    computer = Computer(tmp_path, monkeypatch, system="Darwin")
    good = plistlib.dumps({"Label": "made-up", "StartCalendarInterval": {"Hour": 3, "Minute": 30}})
    for stem, content in (("com.test.data-sweep", good), ("com.test.creds-check", body(good))):
        for folder in (computer.generated, computer.native):
            (folder / f"{stem}.plist").write_bytes(content)
        os.utime(computer.native / f"{stem}.plist", (at(1).timestamp(), at(1).timestamp()))
        computer.rows.append({"source": str(computer.generated / f"{stem}.plist"), "scope": "fleet",
                              "fleet": "example", "bot": None, "enroll": True, "platform": "Darwin"})
    rows = {job.name: job.verdict.why for job in computer.survey().jobs}
    assert rows == {"data-sweep": "a Mac keeps no record of a job's last run",
                    "creds-check": "its schedule cannot be read"}


def test_a_timer_with_an_hour_no_clock_has_costs_its_own_row_only(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.job("claudlobby-plane-expire", ("OnCalendar=*-*-* 25:00:00",))
    computer.ran("claudlobby-plane-prune", at(10, 5))
    computer.ran("claudlobby-plane-expire", at(10, 5))
    rows = {job.name: (job.verdict.state, job.verdict.why) for job in computer.survey().jobs}
    assert rows == {"plane-prune": ("ran", ""), "plane-expire": ("not known", "its schedule cannot be read")}


# -- the words ---------------------------------------------------------------

def test_the_table_says_both_times_of_a_caught_up_run_and_why_a_row_is_not_known(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00", "Persistent=true"))
    computer.job("claudlobby-plane-expire", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", at(10, 9, 2))
    computer.ran("claudlobby-plane-expire", result="exec-condition")
    computer.boots = [{"started_at": "2031-03-10T09:00:00Z", "last_wrote": "2031-03-10T01:00:00Z",
                       "last_wrote_by": "journal", "ended": "clean", "clock": "confirmed", "boots_between": 0}]
    text = "\n".join(job_runs.lines(computer.survey()))
    assert "caught up: planned 2031-03-10 05:00 UTC (computer off), ran 2031-03-10 09:02 UTC" in text
    assert "held at the last start" in text


def test_the_doctors_line_warns_for_a_miss_and_counts_what_is_not_known(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.job("claudlobby-plane-expire", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", at(9, 5))
    computer.ran("claudlobby-plane-expire", result="exec-condition")
    assert job_runs.summary(computer.survey()) == (
        "warn", "1 timed job(s) missed their last planned run: plane-prune; not known for 1 "
                "(`claudlobby host job status`)")


def test_not_known_alone_is_no_warning_and_is_never_called_fine(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-expire", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-expire", result="exec-condition")
    assert job_runs.summary(computer.survey()) == (
        "pass", "no daily or weekly job is known to have missed its last planned run; not known for 1 "
                "(`claudlobby host job status`)")


def test_every_run_seen_is_said_as_that(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", at(10, 5))
    assert job_runs.summary(computer.survey()) == (
        "pass", "every daily and weekly job has run since its last planned time")


def test_a_computer_with_no_timed_job_gets_no_line(tmp_path, monkeypatch):
    assert job_runs.summary(Computer(tmp_path, monkeypatch).survey()) is None


# -- the command and the doctor ----------------------------------------------

def test_a_team_that_the_applied_settings_do_not_have_is_refused(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    real = computer.snapshot
    monkeypatch.setattr(active_config, "read_current_config",
                        lambda root, **kwargs: {**real(root), "fleets": {"example": {}}})
    with pytest.raises(LookupError):
        computer.survey("exmaple")


def test_the_command_is_one_of_the_cli_and_gives_the_same_rows_to_a_program(tmp_path, monkeypatch):
    parser = argparse.ArgumentParser()
    register_subparsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["host", "job", "status", "--json"])
    assert args.public_command == "host.job.status"

    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", at(9, 5))
    monkeypatch.setattr(context, "generated_selectors", lambda *, fleet=None: (None, None))
    monkeypatch.setattr(context, "resolve_paths",
                        lambda *, root=None: SimpleNamespace(root=tmp_path, package=computer.package))
    monkeypatch.setattr(job_runs, "_now", lambda: NOW)
    output = host_jobs.dispatch(SimpleNamespace(public_command="host.job.status", seed=False, fleet=None, root=None))
    row, = output.data["jobs"]
    assert (row["name"], row["state"], row["planned"], row["last_run"]) == (
        "plane-prune", "missed", "2031-03-10T05:00:00+00:00", "2031-03-09T05:00:00+00:00")
    assert any("plane-prune" in line for line in output.lines)


def test_the_doctor_says_job_runs_once_for_an_installed_release_only(tmp_path, monkeypatch):
    computer = Computer(tmp_path, monkeypatch)
    computer.job("claudlobby-plane-prune", ("OnCalendar=*-*-* 05:00:00",))
    computer.ran("claudlobby-plane-prune", at(9, 5))
    monkeypatch.setattr(job_runs, "_now", lambda: NOW)
    fleet = SimpleNamespace(name="example")
    report = doctor.DoctorReport()
    doctor.check_job_runs(fleet, SimpleNamespace(root=tmp_path, package=computer.package), report)
    assert [(check.name, check.status) for check in report.checks] == [("job runs", "warn")]
    source = doctor.DoctorReport()
    doctor.check_job_runs(fleet, SimpleNamespace(root=tmp_path, package=SimpleNamespace(installation=None)), source)
    assert source.checks == []
    assert "check_job_runs(fleet, paths, report)" in inspect.getsource(doctor.run_doctor)
