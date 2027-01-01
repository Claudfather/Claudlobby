"""Public `host update history` (#2811): the versions that this computer had, and the one of a given time."""

from __future__ import annotations

from dataclasses import asdict
import os
from pathlib import Path

from ..command_result import CommandFailure, CommandOutput

_BY = {"install": "installed", "update": "update"}
_KEPT = "bots that ran kept the version from before until they started again."


def _how(one) -> str:
    return _BY.get(one.by) or f"by hand ({one.action})"


def _update_line(one: dict) -> str:
    what = (f"{one['from'][:9]} to {one['to'][:9]}" if one["from"] != one["to"] else f"{one['to'][:9]}, no change of version")
    when = f"{one['started'] or 'start not on record'} to {one['ended'] or 'end not on record'}"
    if one["result"] == "refused":
        return f"{what}: refused, no bot was stopped for it."
    if one["result"] == "unfinished":
        when = f"since {one['started']}" if one["started"] else "no bot was stopped yet"
    return f"{what}: {when}, {one['result']}."


def _listed(history, visible) -> tuple[str, ...]:
    lines, newest = [], history.versions[-1]
    for one in reversed(history.versions):
        lines.append(f"{one.since}  {one.version[:9]}  {_how(one)}"
                     + ("  there now" if one is newest and one.version == history.version_now else ""))
        if one.lines_missing:
            lines.append(f"  After {one.since} lines are missing in Git's log: what came between is not on record.")
        elif one.until is not None and one.until < one.since:
            lines.append(f"  The clock of this computer went back here, from {one.since} to {one.until} or earlier.")
    if any(one.by == "hand" for one in history.versions):
        lines.append(f"After a change by hand, {_KEPT}")
    if history.updates:
        lines.append("Updates, each from its first stop to its end:")
        lines += map(_update_line, history.updates)
    if history.closed:
        lines.append("Closed, nothing changed:")
        lines += [f"{one['at']}  {one['version'][:9]}  {visible(one['reason'])}" for one in history.closed]
    lines.append(f"This computer's record starts at {history.starts}."
                 + (f" Older lines are gone; {history.older[:9]} was there before." if history.older else ""))
    if history.unread:
        lines.append(f"Could not be read: {'; '.join(history.unread)}.")
    return tuple(lines)


def _then(one, during) -> tuple[str, ...]:
    lines = [f"{one.version}  from {one.since}" + (f" to {one.until}" if one.until else "")]
    if one.by == "hand":
        lines.append(f"Changed by hand ({one.action}): {_KEPT}")
    if during is None:
        lines.append("Whether an update was at work then is not on record.")
    elif during and during["ended"]:
        lines.append(f"An update was at work then, from {during['started']} to {during['ended']}: "
                     "bots that were not back yet ran nothing.")
    elif during:
        lines.append(f"An update has been at work since {during['started']} and is not finished: "
                     "bots that are not back yet run nothing.")
    return tuple(lines)


def dispatch(args) -> CommandOutput:
    from ..standalone.installation import InstallationError, read_installation
    from ..plain_words import visible
    from ..update_history import HistoryError, read_history, update_at, version_at

    if args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "the versions belong to this computer and to no team: "
                                                 "leave --fleet and --seed out")
    selected = os.environ.get("CLAUDLOBBY_INSTALLATION")
    if not selected:
        raise CommandFailure("conflict", "this runs from a checkout and not from an installation, so no version is on record",
                             hint="Run the installed claudlobby command.")
    try:
        history = read_history(read_installation(Path(selected)))
        if args.as_of is None:
            data = {"record_starts": history.starts, "version_now": history.version_now, "older_version": history.older,
                    "versions": [asdict(one) for one in reversed(history.versions)], "updates": list(history.updates),
                    "closed": list(history.closed), "unread": list(history.unread)}
            return CommandOutput(data, lines=_listed(history, visible))
        moment, one = version_at(history, args.as_of)
    except InstallationError as exc:
        raise CommandFailure("unavailable", str(exc)) from exc
    except HistoryError as exc:
        hint = "claudlobby host update history lists what is on record." if exc.code == "conflict" else None
        raise CommandFailure(exc.code, str(exc), hint=hint) from exc
    during = update_at(history, moment)
    data = {"as_of": moment, "record_starts": history.starts, "version": one.version, "since": one.since, "until": one.until,
            "by": one.by, "action": one.action, "during_update": during, "unread": list(history.unread)}
    return CommandOutput(data, lines=_then(one, during))
