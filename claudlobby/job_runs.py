"""Which timed jobs ran when they were planned, and which the computer missed while it was off (#1597).

Judged from the applied settings, the installed unit files, what the service manager says and the record of
this computer's starts. Reads only. A row never says a job ran unless the service manager says it did.
"""

from __future__ import annotations

import os
import platform
import plistlib
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from xml.parsers.expat import ExpatError
from zoneinfo import ZoneInfo

from . import active_config, host_boot_record

GRACE = timedelta(minutes=15)  # on top of a timer's random delay, before its planned run is judged
_HOURLY = timedelta(hours=1)  # how long the computer can have gone on after the last thing on record
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_CALENDAR = re.compile(rf"(?:({'|'.join(_DAYS)}) )?\*-\*-\* (\d\d):(\d\d)(?::(\d\d))?$")
_STAMP = re.compile(r"(?:\w{3} )?(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC$")
_PROPERTIES = "Id,ActiveState,Result,ExecMainStartTimestamp,InactiveEnterTimestamp,ActiveEnterTimestamp"
NOT_TIMED = "not timed"
ANCHORED = "# Anchored to the clock"  # the composer marks its own interval form with this comment
HELD = ("held at the last start, as an update starts the jobs, so an earlier run is no longer on record: "
        "the next run settles it")


class JobReadError(RuntimeError):
    """The service manager did not answer in a form this can read."""


@dataclass(frozen=True)
class Schedule:
    kind: str  # "daily", "weekly" or "interval"
    weekday: int | None = None  # Monday is 0
    hour: int = 0
    minute: int = 0
    second: int = 0
    delay: int = 0  # seconds the service manager may add at random
    utc: bool = False  # a time on the UTC clock, not the computer's


@dataclass(frozen=True)
class Seen:
    """What the service manager says of one job. A Mac says nothing."""

    running_since: datetime | None = None
    started: datetime | None = None  # the service's last start, if it still has one
    result: str = ""
    inactive_since: datetime | None = None
    timer_since: datetime | None = None


@dataclass(frozen=True)
class Verdict:
    state: str  # off, running, ran, caught up, missed, not known, interval
    why: str = ""


@dataclass(frozen=True)
class Job:
    name: str
    scope: str  # "host" or "fleet"
    fleet: str | None
    verdict: Verdict
    planned: datetime | None = None
    seen: Seen = Seen()


@dataclass(frozen=True)
class Survey:
    jobs: tuple[Job, ...]
    zone: object = timezone.utc
    linux: bool = True
    issues: tuple[str, ...] = field(default=())  # what could not be read


def _now() -> datetime:
    return datetime.now(timezone.utc)


def systemd_schedule(text: str) -> Schedule | None:
    """The schedule one timer file states, or None where this cannot read it."""
    rows = [line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#")]
    if sum(key == "OnCalendar" for key, _ in rows) > 1:
        return None  # one of two times is never judged for the whole job
    values = dict(rows)
    calendar = values.get("OnCalendar", "").strip()
    delay = values.get("RandomizedDelaySec", "0").strip()
    if not calendar:
        return Schedule("interval") if {"OnUnitActiveSec", "OnActiveSec"} & values.keys() else None
    if ANCHORED in text or "/" in calendar or "*:" in calendar:  # spread over the clock, not a time of day
        return Schedule("interval")
    match = _CALENDAR.match(calendar.removesuffix(" UTC"))
    if not match or not delay.isdigit():
        return None
    day, hour, minute, second = match.groups()
    return Schedule("weekly" if day else "daily", _DAYS.index(day) if day else None, int(hour), int(minute),
                    int(second or 0), int(delay), calendar.endswith(" UTC"))


def launchd_schedule(content: bytes) -> Schedule | str | None:
    """The schedule one launchd file states; `NOT_TIMED` for a service that no clock starts."""
    body = plistlib.loads(content)
    if "StartInterval" in body:
        return Schedule("interval")
    calendar = body.get("StartCalendarInterval")
    if calendar is None:
        return NOT_TIMED
    if not isinstance(calendar, dict) or not {"Hour", "Minute"} <= calendar.keys():
        return None
    day = calendar.get("Weekday")  # Sunday is 0, and also 7
    return Schedule("daily" if day is None else "weekly", None if day is None else (day - 1) % 7,
                    calendar["Hour"], calendar["Minute"])


def planned(schedule: Schedule, now: datetime, zone) -> datetime | None:
    """The newest planned time whose latest start is past, on the computer's own clock or the UTC one."""
    zone = timezone.utc if schedule.utc else zone
    slack = timedelta(seconds=schedule.delay) + GRACE
    today = now.astimezone(zone).date()
    for back in range(16):  # two weeks and a day: a weekly run can fall back over a week the clock skipped
        day = today - timedelta(days=back)
        if schedule.weekday not in (None, day.weekday()):
            continue
        moment = datetime.combine(day, time(schedule.hour, schedule.minute, schedule.second), tzinfo=zone)
        if moment.astimezone(timezone.utc).astimezone(zone) != moment:
            continue  # the clock skips this time that day, and the service manager has no run for it
        if moment.astimezone(timezone.utc) + slack <= now:
            return moment
    return None


def off_stretches(boots: list[dict], *, linux: bool) -> list[tuple[datetime, datetime]]:
    """When this computer was off, as far as the record of its starts can say."""
    stretches = []
    for boot in boots:
        if boot.get("clock") != "confirmed" or (linux and boot.get("boots_between") != 0):
            continue
        try:
            began, ended = (datetime.fromisoformat(boot[key].replace("Z", "+00:00"))
                            for key in ("last_wrote", "started_at"))
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
        # The health check writes once an hour, and after an end that was not clean the last lines can be lost.
        if boot.get("last_wrote_by") == "health check" or boot.get("ended") != "clean":
            began += _HOURLY
        if began < ended:
            stretches.append((began, ended))
    return stretches


def judge(schedule: Schedule, due: datetime, seen: Seen, *, on: bool, written: datetime, offs: list,
          linux: bool) -> Verdict:
    """Whether the planned run at *due* happened. The first rule that fits decides."""
    if not on:
        return Verdict("off", "off in the settings")
    if seen.running_since:
        return Verdict("running")
    off = any(began <= due < ended for began, ended in offs)
    if seen.started and seen.started >= due:
        return Verdict("caught up", "computer off") if off else Verdict("ran")
    if not seen.started and seen.result == "exec-condition":
        # A skipped start drops the start time. A planned run after that skip would have left one.
        if not seen.inactive_since or seen.inactive_since >= due:
            return Verdict("not known", HELD)
    elif not seen.started and seen.result not in ("", "success"):
        return Verdict("not known", f"the last start failed ({seen.result})")
    if written > due:
        return Verdict("not known", "the timer file was written after the planned time")
    if off:
        return Verdict("missed", "computer off")
    if not linux:
        return Verdict("not known", "a Mac keeps no record of a job's last run")
    if seen.timer_since and seen.timer_since <= due:
        return Verdict("missed", "computer was on")
    return Verdict("not known", "no run since the planned time, and nothing shows whether the computer was off "
                                "or the timer active then")


def parse_show(text: str) -> dict[str, dict[str, str]]:
    """`systemctl show` of several units: one block each, by its Id."""
    units = {}
    for block in text.split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if unit := values.get("Id"):
            units[unit] = values
    return units


def _stamp(values: dict, key: str) -> datetime | None:
    text = values.get(key, "").strip()
    if text in ("", "n/a"):
        return None
    if not (match := _STAMP.match(text)):
        raise JobReadError(f"unreadable time: {key}")
    return datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def seen(units: dict, stem: str) -> Seen:
    try:
        service, timer = units[f"{stem}.service"], units[f"{stem}.timer"]
    except KeyError as exc:
        raise JobReadError(f"no answer for {exc.args[0]}") from None
    started = _stamp(service, "ExecMainStartTimestamp")
    running = service.get("ActiveState") in ("activating", "active", "deactivating", "reloading")
    return Seen(running_since=started if running else None, started=started, result=service.get("Result", ""),
                inactive_since=_stamp(service, "InactiveEnterTimestamp"),
                timer_since=_stamp(timer, "ActiveEnterTimestamp") if timer.get("ActiveState") == "active" else None)


def show_units(units: list[str]) -> str:
    """One `systemctl --user show` for every unit, in UTC whatever the caller's own time zone is."""
    try:
        done = subprocess.run(["systemctl", "--user", "show", "--property", _PROPERTIES, *units],
                              capture_output=True, text=True, timeout=30,
                              env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise JobReadError(str(exc)) from exc
    if done.returncode:
        raise JobReadError("systemctl show failed")
    return done.stdout


def local_zone():
    """The computer's time zone, which timers run on. Not this process's `TZ`."""
    with open("/etc/localtime", "rb") as handle:
        return ZoneInfo.from_file(handle)


def _families(rows: list[dict], fleet: str | None, packaged: tuple[str, ...]) -> list[tuple]:
    """(name, scope, fleet, stem, rows) for the computer's and the selected team's units."""
    found: dict[tuple, list[dict]] = {}
    for row in rows:
        source = Path(row["source"])
        if row["bot"] or source.stem.endswith("@") or (row["scope"] == "fleet" and fleet not in (None, row["fleet"])):
            continue
        found.setdefault((row["scope"], row["fleet"] or "", source.stem), []).append(row)
    families = []
    for (scope, team, stem), members in sorted(found.items()):
        if scope == "host":
            name = max((job for job in packaged if stem.endswith(f"-{job}")), key=len, default=stem)
        else:
            name = stem.rsplit(".", 1)[-1]
        families.append((name, scope, team or None, stem, members))
    return families


def survey(root: Path, package, fleet: str | None, *, now: datetime | None = None) -> Survey:
    """Every timed job that the applied settings give this computer and *fleet* (every team when None)."""
    from .config import load_host_jobs

    now = now or _now()
    snapshot = active_config.read_current_config(root, installation=package.installation,
                                                 revision=package.source_revision)
    placement = snapshot.get("supervision") or {}
    manager = placement.get("manager") or platform.system()
    linux = manager == "Linux"
    if fleet is not None and fleet not in snapshot.get("fleets", {fleet: None}):
        raise LookupError(fleet)
    native = Path(placement["directory"])
    issues = []
    try:
        zone = local_zone()
    except (OSError, ValueError):
        return Survey((), linux=linux, issues=("the computer's time zone cannot be read",))
    try:
        offs = off_stretches(host_boot_record.read_boots(root), linux=linux)
    except host_boot_record.BootRecordError:
        offs = []
        issues.append("the record of starts cannot be read, so no time the computer was off is known")

    timed, asked = [], []
    rows = [row for row in snapshot["units"] if row["platform"] == manager]
    for name, scope, team, stem, members in _families(rows, fleet, tuple(load_host_jobs())):
        unit = f"{stem}.timer" if linux else f"{stem}.plist"
        row = next((row for row in members if Path(row["source"]).name == unit), None)
        if row is None:
            continue
        on = any(member["enroll"] for member in members)
        installed = native / unit
        written = None
        try:
            # A switched-on job is judged by the file the service manager reads; its link's time counts too.
            path = installed if on and installed.exists() else Path(row["source"])
            content = path.read_bytes()
            schedule = systemd_schedule(content.decode()) if linux else launchd_schedule(content)
            if installed.exists():
                written = datetime.fromtimestamp(max(installed.lstat().st_mtime, installed.stat().st_mtime),
                                                 timezone.utc)
        except (OSError, ValueError, TypeError, AttributeError, ExpatError, plistlib.InvalidFileException):
            schedule = None  # one bad file costs its own row, never the answer
        if schedule == NOT_TIMED:
            continue
        timed.append((name, scope, team, stem, on, schedule, written))
        if linux and on and written:
            asked += [f"{stem}.service", f"{stem}.timer"]

    answers: dict = {}
    if asked:
        try:
            answers = parse_show(show_units(asked))
        except JobReadError:
            issues.append("the scheduler cannot be read")

    jobs = []
    for name, scope, team, stem, on, schedule, written in timed:
        due, observed, trouble = None, Seen(), ""
        if schedule and schedule.kind != "interval":
            try:
                due = planned(schedule, now, zone)
            except (ValueError, TypeError):
                schedule = None  # a time that no clock has
        if linux and on and written:
            try:
                observed = seen(answers, stem)
            except JobReadError:
                trouble = "what the scheduler says of it cannot be read"
        if not on:
            verdict = Verdict("off", "off in the settings")
        elif schedule is None:
            verdict, trouble = Verdict("not known", "its schedule cannot be read"), ""
        elif written is None:
            verdict = Verdict("not known", "it is on and not installed (`claudlobby host doctor`)")
        elif trouble:
            verdict = Verdict("not known", trouble)
        elif schedule.kind == "interval":
            verdict = Verdict("interval")
        elif due is None:
            verdict = Verdict("not known", "no planned time is past yet")
        else:
            verdict = judge(schedule, due, observed, on=on, written=written, offs=offs, linux=linux)
        jobs.append(Job(name, scope, team, verdict, due, observed))
    return Survey(tuple(jobs), zone, linux, tuple(issues))


def payload(found: Survey, fleet: str | None) -> dict:
    """The same rows for a program to read; times carry the computer's offset."""
    def stamp(moment):
        return moment.astimezone(found.zone).isoformat() if moment else None

    return {"fleet": fleet, "not_read": list(found.issues), "jobs": [
        {"name": job.name, "scope": job.scope, "fleet": job.fleet, "state": job.verdict.state,
         "why": job.verdict.why, "planned": stamp(job.planned), "last_run": stamp(job.seen.started),
         "last_result": job.seen.result if job.seen.started and not job.seen.running_since else None}
        for job in found.jobs]}


def _when(moment: datetime, zone) -> str:
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _last_run(job: Job, found: Survey) -> str:
    if not found.linux:
        return "not known"
    if not job.seen.started:
        return "not known since this start"
    how = "" if job.seen.running_since else " ok" if job.seen.result == "success" else f" failed ({job.seen.result})"
    return _when(job.seen.started, found.zone) + how


def _missed(job: Job, found: Survey) -> str:
    state, why = job.verdict.state, job.verdict.why
    if state == "missed":
        return f"{_when(job.planned, found.zone)} ({why})"
    if state == "caught up":
        return (f"caught up: planned {_when(job.planned, found.zone)} ({why}), "
                f"ran {_when(job.seen.started, found.zone)}")
    if state == "not known":
        return f"not known: {why}"
    if state == "running":
        return f"running since {_when(job.seen.running_since, found.zone)}"
    return "off in the settings" if state == "off" else "-"


def lines(found: Survey) -> list[str]:
    """What `host job status` prints."""
    if not found.jobs:
        return [*(f"Not known: {issue}." for issue in found.issues)] or ["No timed job is in the applied settings."]
    rows = [("JOB", "TEAM", "PLANNED", "LAST RUN", "MISSED")]
    for job in found.jobs:
        due = _when(job.planned, found.zone) if job.planned else "-"
        rows.append((job.name, job.fleet or "(computer)", "by interval" if job.verdict.state == "interval" else due,
                     _last_run(job, found), _missed(job, found)))
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    table = ["  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[4]]) for row in rows]
    return table + [f"Not known: {issue}." for issue in found.issues]


def summary(found: Survey) -> tuple[str, str] | None:
    """The doctor's line: a warning for a miss or an unreadable source only. None with nothing to judge."""
    judged = [job for job in found.jobs if job.verdict.state not in ("off", "interval")]
    if not judged and not found.issues:
        return None
    missed = sorted(job.name for job in judged if job.verdict.state == "missed")
    unknown = sum(job.verdict.state == "not known" for job in judged)
    tail = (f"; not known for {unknown}" if unknown else "")
    see = " (`claudlobby host job status`)"
    if missed:
        return "warn", f"{len(missed)} timed job(s) missed their last planned run: {', '.join(missed)}{tail}{see}"
    if found.issues:
        return "warn", f"whether timed jobs were missed is not known: {'; '.join(found.issues)}{see}"
    if unknown:
        return "pass", f"no daily or weekly job is known to have missed its last planned run{tail}{see}"
    return "pass", "every daily and weekly job has run since its last planned time"
