"""What ``host doctor`` says about Claude Code (#1639).

Which version a start runs, what else is installed on its PATH, how the last
daily update ended, and which running bots are still on another version.

One program start answers for every bot that starts the same program: a running
bot's version comes from Claude Code's own record of its process, so nothing is
run per bot. This is a report: a failure inside it is a warning line, never a
failed doctor run of its own.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from . import claude_version, native_session

JOB = "claude-update"
RETRY = "claudlobby host update runtime"
_OUTCOMES = ("running", "updated", "unchanged", "failed", "blocked", "skipped")
_RECORD_LIMIT = 8192
#: A program that somebody else chose: the daily update does not move it.
_PINNED = {
    "env": "pinned by CLAUDE_BIN; the daily update does not move it",
    "setup": "the copy website setup installed; the daily update does not move it",
}
_REPAIR = {"env": "set CLAUDE_BIN to a program that runs", "setup": "run website setup again"}
_RANK = {"pass": 0, "warn": 1, "fail": 2}
#: A run of the daily update that reached its end has had its chance to bring the
#: bots' copy up.
_ENDED = ("updated", "unchanged", "failed", "blocked")
#: A daily update whose last run is older than this has stopped running.
_STALE = timedelta(days=7)


def _number(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def read_record(path) -> tuple[dict | None, bool]:
    """The update job's record of its last run: ``(record, False)``.

    ``(None, False)`` when there is none, ``(None, True)`` when there is one
    that cannot be read.
    """
    try:
        with open(path, "rb") as stream:
            raw = stream.read(_RECORD_LIMIT + 1)
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        if len(raw) > _RECORD_LIMIT:
            raise ValueError()
        record = json.loads(raw)
        if (record["outcome"] not in _OUTCOMES
                or datetime.fromisoformat(record["at"]).tzinfo is None
                or not all(isinstance(record[key], str | None) for key in ("from", "to", "why"))):
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        return None, True
    return record, False


def _landed(path) -> datetime | None:
    """When a program was put here: its change time, because the dates a package
    gives its own files can be old. None when it cannot be read."""
    try:
        return datetime.fromtimestamp(os.stat(path).st_ctime, timezone.utc)
    except OSError:
        return None


def _changed(path, zone) -> datetime | None:
    """When the file at ``path`` was last written to, in ``zone``."""
    try:
        return datetime.fromtimestamp(os.stat(path).st_mtime, zone)
    except OSError:
        return None


def _stopped_running(record, log, now) -> datetime | None:
    """When the daily update last ran, if that is more than a week ago: by its
    record, or with none by its log."""
    ran = datetime.fromisoformat(record["at"]) if record else _changed(log, now.tzinfo)
    return ran if ran and now - ran > _STALE else None


def _when(at) -> str:
    return f"{at.day} {at:%b %H:%M}"


def _missed(newer, record, updates_on) -> list:
    """The newer installs the daily update did not bring the bots up to.

    With the update off it is all of them. With it on, only those that were
    there before its last run ended: the next run takes care of the others.
    """
    if not updates_on:
        return newer
    if record is None or record["outcome"] not in _ENDED:
        return []
    ran = datetime.fromisoformat(record["at"])
    return [other for other in newer if (landed := _landed(other.path)) and landed < ran]


def _program(starts, others, record, updates_on, *, stale, log) -> tuple[str, list[str]]:
    """What a start runs, when it runs, beside what else is installed."""
    head = f"bots start {starts.version} ({starts.path})"
    pinned = _PINNED.get(starts.source)
    newer = [other for other in others
             if other.version and _number(other.version) > _number(starts.version)]
    status, parts = "pass", []
    if pinned:
        parts.append(f"{head}, {pinned}")
    elif newer:
        missed = _missed(newer, record, updates_on)
        named = max(missed or newer, key=lambda other: _number(other.version))
        parts.append(f"{head}, but {named.version} is also installed ({named.path})")
        if missed:
            status = "warn"
            if not updates_on:
                parts.append(f"Update the copy bots start: {RETRY}")
            else:
                # A run has had its chance and bots still start the older copy:
                # running the same update again is no help.
                parts.append("The last daily update did not bring the bots' copy up")
                if not stale and record["outcome"] in ("updated", "unchanged"):
                    parts.append(f"Log: {log}")  # the other endings name it themselves
                parts.append("Remove the copy nobody uses, or name one with CLAUDE_BIN")
        elif not stale:
            parts.append("The next daily update brings the bots' copy up")
        others = [other for other in others if other is not named]
    else:
        parts.append(head)
    return status, parts + _also(others)


def _also(others) -> list[str]:
    """The installs that no bot starts, as a part of the line."""
    if not others:
        return []
    return ["Also installed, started by no bot: " + ", ".join(
        f"{other.version} ({other.path})" if other.version else f"{other.path} (version not readable)"
        for other in others)]


def _update(record, *, record_broken, updates_on, log, now) -> tuple[str, str]:
    """How the last run of the daily update ended."""
    if record_broken:
        return "pass", "The update record cannot be read"
    if record is None:
        if not updates_on:
            return "pass", "The daily update is off, so nothing updates it"
        ran = _stopped_running(None, log, now)
        if ran:
            return "warn", (f"The daily update last ran {_when(ran)}, going by its log. "
                            f"Log: {log}. Run it by hand: {RETRY}")
        return "pass", "No update recorded yet"
    at = datetime.fromisoformat(record["at"])
    when = _when(at)
    age = now - at
    if age > _STALE:
        if updates_on:
            return "warn", f"The daily update last ran {when}. Log: {log}. Run it by hand: {RETRY}"
        return "pass", f"The daily update is off; it last ran {when}"
    outcome, why = record["outcome"], record["why"] or "no reason recorded"
    if outcome == "running":
        if age < timedelta(hours=1):
            return "pass", f"An update started {when} and has not ended yet"
        return "warn", f"The update started {when} did not finish. Log: {log}. Retry: {RETRY}"
    if outcome == "failed":
        return "warn", f"The update failed {when}: {why}. Log: {log}. Retry: {RETRY}"
    if outcome == "blocked":
        return "warn", f"The update could not run {when}: {why}. Log: {log}"
    if outcome == "updated":
        before = f"{record['from']} → " if record["from"] else "now "
        return "pass", f"Last update {when}: {before}{record['to']}"
    if outcome == "unchanged":
        return "pass", f"Last update {when}: already on {record['to']}"
    return "pass", ""  # skipped: the pin's own words say why nothing moves it


def _own_part(bots, found, *, listed) -> tuple[str, str] | None:
    """What is said of a program that some bots name with CLAUDE_BIN, beside the
    one in the line's head. A program that runs is named only where ``listed``."""
    who = ", ".join(bots)
    if found.state in ("failed", "missing"):
        return "fail", (f"{who}: the program CLAUDE_BIN names does not run ({found.why}), so a restart will not "
                        f"bring {'it' if len(bots) == 1 else 'them'} back. Set CLAUDE_BIN to a program that runs")
    if found.state != "measured":
        return "warn", f"{who}: could not read the version of the program CLAUDE_BIN names: {found.why}"
    if not listed:
        return None
    return "pass", f"{who} start{'s' if len(bots) == 1 else ''} {found.version} ({found.path}), named by CLAUDE_BIN"


def host_line(starts, others, record, *, record_broken, updates_on, log, now, own=(), unknown=()) -> tuple[str, str]:
    """The computer's line: ``(status, text)``.

    ``starts`` is the program in the line's head: what a bot that names none
    starts, or the one program every other bot names. None when there is no such
    program. ``own`` holds ``(bots, report)`` for each further program bots name,
    and ``unknown`` the bots whose CLAUDE_BIN only their shell can read.
    """
    stale = updates_on and not record_broken and _stopped_running(record, log, now)
    if starts is None:
        status, parts = "pass", _also(others)
    elif starts.state in ("failed", "missing"):
        status = "fail"
        parts = [f"the program bots start does not run ({starts.why}): a bot that restarts will not come back",
                 f"Repair: {_REPAIR.get(starts.source, RETRY)}"]
    elif starts.state != "measured":
        status, parts = "warn", [f"could not read the version bots start: {starts.why}"]
    else:
        status, parts = _program(starts, others, record, updates_on, stale=stale, log=log)
    for bots, found in own:
        said = _own_part(bots, found, listed=starts is None)
        if said:
            status = max(status, said[0], key=_RANK.__getitem__)
            parts.append(said[1])
    if unknown:
        parts.append(f"What {', '.join(unknown)} start{'s' if len(unknown) == 1 else ''} is not known: "
                     "CLAUDE_BIN needs a shell to be read")
    update, sentence = _update(record, record_broken=record_broken, updates_on=updates_on, log=log, now=now)
    status = max(status, update, key=_RANK.__getitem__)
    return status, ". ".join(part.rstrip(".") for part in [*parts, sentence] if part)


def bots_line(rows) -> tuple[str, str] | None:
    """One fleet's line: how many bots run what their next start picks.

    A bot on another version is information: every update leaves running bots
    behind until their next start.
    """
    if not rows:
        return None
    known = [row for row in rows if row["running"] and row["version"]]
    down = sum(row["running"] is False for row in rows)
    unknown = len(rows) - len(known) - down
    apart = ", ".join(text for text in (down and f"{down} not running", unknown and f"{unknown} not known") if text)
    targets = {row["starts"] for row in rows if row["starts"]}
    if not targets or any(row["starts"] is None for row in known):
        counts = Counter(row["version"] for row in known)
        parts = [", ".join(f"{n} bot{'s run' if n > 1 else ' runs'} {version}"
                           for version, n in sorted(counts.items(), key=lambda item: _number(item[0])))]
    else:
        older: dict[str, list[str]] = {}
        for row in known:
            if row["version"] != row["starts"]:
                older.setdefault(row["version"], []).append(row["bot"])
        current = len(known) - sum(len(names) for names in older.values())
        noun = "bots run" if len(rows) > 1 else "bot runs"
        target = targets.pop() if len(targets) == 1 else "what their next start picks"
        parts = [f"{current} of {len(rows)} {noun} {target}"]
        for version, names in sorted(older.items(), key=lambda item: _number(item[0])):
            verb, whose = ("run", "their") if len(names) > 1 else ("runs", "its")
            parts.append(f"{', '.join(names)} {verb} {version} until {whose} next start")
    return "pass", ". ".join(part for part in [*parts, apart] if part)


def other_installs(starts, root, measure) -> list:
    """Each other ``claude`` a bot's PATH holds, once.

    Not the program a start runs, under any name, and not the versions the
    staged update keeps: those are its own, not installs.
    """
    staged = os.path.realpath(Path(root) / "state" / "claude") + os.sep
    seen = {os.path.realpath(starts.path)} if starts.path else set()
    found = []
    for directory in (starts.launch_path or "").split(os.pathsep):
        program = os.path.join(directory, "claude")
        if not directory or not os.path.isfile(program) or not os.access(program, os.X_OK):
            continue
        real = os.path.realpath(program)
        if real not in seen and not real.startswith(staged):
            seen.add(real)
            found.append(measure(program))
    return found


def _updates_on() -> bool:
    from .composer import _host_job_armed
    from .config import load_host_jobs

    job = load_host_jobs().get(JOB)
    return job is not None and _host_job_armed(JOB, job)


class ClaudeCode:
    """One doctor run's look at Claude Code, across the fleets it covers."""

    def __init__(self, paths, now: datetime | None = None):
        self.paths = paths
        self.now = now or datetime.now().astimezone()
        self.used = False
        self.fleets: dict[str, list[dict]] = {}
        self._reports: dict = {}
        self._own_programs: set[str] = set()
        #: Each program a bot starts, with those bots; None for what a start picks by itself.
        self._programs: dict[str | None, list[str]] = {}
        self._unknown: list[str] = []
        self._shown: dict | None = None

    def program_of(self, name, bot, paths, timeout: float | None = None) -> tuple[str | None, bool]:
        """What a start of this bot gets as CLAUDE_BIN: ``(program, True)``,
        ``(None, True)`` when nothing names one, ``(None, False)`` when only its
        shell can read the value.

        A start loads bot.conf, with what fleet.yaml gives the bot, and the
        ``.env`` levels after it, and only then settles its program. So a level
        that sets this name decides, with an empty value too. (The session gets
        the other order, but by then the program is chosen.)

        ``timeout`` is the limit, in seconds, of the process that reads the levels.
        """
        from .env_tiers import IN_FLEET_YAML, with_fleet_yaml
        from .path_audit import _anchor_values, _resolve_anchor_tokens

        levels = paths.env_resolved(name, **({} if timeout is None else {"timeout": timeout}))
        found = levels.get("CLAUDE_BIN")
        if found is None:
            found = with_fleet_yaml(levels, name, bot, paths).get("CLAUDE_BIN")
        value = found.value if found else ""
        if "$" in value and found.tier not in IN_FLEET_YAML:  # fleet.yaml's are resolved already
            value = _resolve_anchor_tokens(value, _anchor_values(bot, paths))
        if "$" in value:
            return None, False
        # The start puts the text into a command that the session's shell runs, and that shell fills in a leading ~.
        return os.path.expanduser(value) or None, True

    def _starts(self, program: str | None):
        """The report on what a bot starts, measured once per program: the one its
        CLAUDE_BIN names, or with None what a start picks by itself."""
        if program not in self._reports:
            if program is None:
                found = claude_version.report(self.paths, unpinned=True)
            else:
                found = claude_version.report(self.paths, program)._replace(source="env")
            self._reports[program] = found
        return self._reports[program]

    def check_fleet(self, fleet, report, paths=None) -> None:
        """Add the fleet's line about its running Claude Code bots."""
        try:
            rows = []
            for name, bot in fleet.bots.items():
                if bot.agent_cli != "claude":
                    continue
                self.used = True  # a computer with no such bot gets no line
                running, version = native_session.running_version((paths or self.paths).bot_runtime(name))
                program, known = self.program_of(name, bot, paths or self.paths)
                if known:
                    self._programs.setdefault(program, []).append(f"{fleet.name}/{name}")
                else:
                    self._unknown.append(f"{fleet.name}/{name}")
                if program:
                    self._own_programs.add(os.path.realpath(program))
                rows.append({"bot": name, "running": running, "version": version,
                             "starts": self._starts(program).version if known else None})
            self.fleets[fleet.name] = [{key: row[key] for key in ("bot", "running", "version")} for row in rows]
            line = bots_line(rows)
            if line:
                report.add("claude-code-running", *line)
        except Exception as exc:  # a report for a person: it never ends the doctor run
            report.add("claude-code-running", "warn", f"could not be checked: {exc}")

    def host_check(self) -> tuple[str, str]:
        """The computer's line, ``(status, text)``; fills :meth:`as_dict`."""
        try:
            # The line's head: what a bot that names no program starts, else the
            # one program every other bot names. A program nobody starts is no head.
            head = None if None in self._programs else (
                next(iter(self._programs)) if len(self._programs) == 1 else False)
            starts = None if head is False else self._starts(head)
            own = [(bots, self._starts(program)) for program, bots in self._programs.items()
                   if program is not None and program != head]
            first = starts or (own[0][1] if own else None)  # whose launch PATH to look along
            others = [] if first is None else [other for other in other_installs(
                first, self.paths.root, lambda program: claude_version.report(self.paths, program))
                if os.path.realpath(other.path) not in self._own_programs]
            state = Path(self.paths.root) / "state"
            record, broken = read_record(state / "claude-update.json")
            updates_on = _updates_on()
            self._shown = {
                "starts": None if starts is None else {
                    "version": starts.version, "path": starts.path, "why": starts.why,
                    "pinned_by": {"env": "CLAUDE_BIN", "setup": "website setup"}.get(starts.source)},
                "bot_programs": [{"path": found.path, "version": found.version, "why": found.why, "bots": bots}
                                 for bots, found in own],
                "bots_not_known": self._unknown,
                "other_installs": [{"path": other.path, "version": other.version} for other in others],
                "last_update": record,
                "updates_on": updates_on,
            }
            return host_line(starts, others, record, record_broken=broken, updates_on=updates_on,
                             log=state / "claude-update.log", now=self.now, own=own, unknown=self._unknown)
        except Exception as exc:  # as above
            self._shown = {"error": str(exc)}
            return "warn", f"could not be checked: {exc}"

    def as_dict(self) -> dict | None:
        """What ``--json`` carries under ``claude_code``; None before :meth:`host_check`."""
        return self._shown
