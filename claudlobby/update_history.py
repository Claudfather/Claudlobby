"""Which version of Claudlobby this computer had at which time (#2811).

Git writes one line into the log of the installation's checkout each time the version there changes. This joins those lines
with what the updater keeps: its record of the newest update, and the updates that were closed. It changes nothing, starts no
Git command that writes, and does not need the Plane. Like every command it holds the shared runtime lock while it runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re

from .git_update import UpdateError, _read_closed, healthy_done, read_update
from .installation import InstallationError, checkout_revision
from .plane.time import instant_key

_LINE = re.compile(r"([0-9a-f]{40}|[0-9a-f]{64}) ([0-9a-f]{40}|[0-9a-f]{64}) [^>]*> (\d+) [+-]\d{4}(?:\t(.*))?")
_BY_HAND = {"commit", "reset", "checkout", "merge"}


class HistoryError(ValueError):
    """The history cannot answer. ``code`` is the public error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Version:
    version: str
    since: str
    until: str | None = None   # the time of the next line, earlier than since where the clock went back. None: no later line
    by: str = "install"        # install, update or hand
    action: str | None = None  # for hand: commit, reset, checkout, merge or other. Never Git's own words behind it
    lines_missing: bool = False  # the next line starts from another version, so something between the two is not on record


@dataclass(frozen=True)
class History:
    versions: tuple[Version, ...]  # the oldest first
    version_now: str | None
    older: str | None              # the version before the first line, when older lines are gone
    updates: tuple[dict, ...]
    closed: tuple[dict, ...]
    unread: tuple[str, ...]

    @property
    def starts(self) -> str:
        return min(_key(one.since) for one in self.versions)


def _utc(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _key(moment: str) -> str:
    return instant_key(moment) or ""


def _origin(old: str, new: str, words: str) -> tuple[str, str | None]:
    """Who changed the version. Git's words tell the updater's merge from the rest, not from the same command typed by hand."""
    if not old.strip("0"):
        return "install", None
    if words == f"merge {new}: Fast-forward":
        return "update", None
    first = re.match(r"[a-z]*", words)[0]
    return "hand", first if first in _BY_HAND else "other"


def _changes(raw: bytes) -> tuple[list[tuple], int]:
    """Each line that changed the version as (old, new, time, by, action), and how many lines cannot be read."""
    changes, broken = [], 0
    for line in raw.decode("utf-8", "replace").split("\n"):
        if not line:
            continue
        try:
            old, new, seconds, words = _LINE.fullmatch(line).groups()
            at = _utc(int(seconds))
        except (AttributeError, ValueError, OverflowError, OSError):
            broken += 1
            continue
        if old != new or not changes:  # a new branch at the same commit changes no version
            changes.append((old, new, at, *_origin(old, new, words or "")))
    return changes, broken


def _update(record: dict) -> dict:
    """What the updater knows of its newest update. ``started`` is when it began to stop the bots, None when not on record."""
    coverage, outcome, dispatch = (value if isinstance(value, dict) else {} for value in map(
        record.get, ("coverage", "job_outcome", "job_dispatch")))
    fenced = coverage.get("fenced") if coverage.get("request_id") == record["request_id"] else None
    started = fenced.get("at") if isinstance(fenced, dict) else None
    done = record["phase"] == "done"
    ended = outcome.get("at") if done and outcome.get("attempt") == dispatch.get("attempt") else None
    return {"request_id": record["request_id"], "from": record["before"], "to": record["target"],
            "started": _utc(started) if type(started) is int else None,
            "ended": _utc(ended) if type(ended) is int else None,
            "result": ("refused" if record.get("mission_refused") else "unfinished" if not done
                       else "finished" if healthy_done(record) else "finished with errors")}


def _closed(state, unread: list[str]) -> list[dict]:
    """The updates that were closed before they changed anything, the newest first."""
    kept, broken = [], 0
    for path in sorted((state / "closed-updates").glob("*.json")):
        one = _read_closed(state, path.stem)
        try:
            kept.append({"request_id": one["request_id"], "version": one["target"], "at": _utc(one["at"]),
                         "reason": str(one["reason"])})
        except (TypeError, KeyError, ValueError, OverflowError, OSError):
            broken += 1
    if broken:
        unread.append(f"{broken} of the updates that were closed")
    return sorted(kept, key=lambda one: one["at"], reverse=True)


def read_history(installation) -> History:
    """Everything on record. A source that cannot be read is named in ``unread``; without Git's log there is no answer."""
    try:
        changes, broken = _changes((installation.source / ".git/logs/HEAD").read_bytes())
    except OSError as exc:
        raise HistoryError("unavailable", "Git's log of the installation, which has its versions, cannot be read") from exc
    if not changes:
        raise HistoryError("unavailable", "Git's log of the installation, which has its versions, has no line that can be read")
    unread = [f"{broken} of the lines in Git's log of the installation"] if broken else []
    try:
        now = checkout_revision(installation.source)
    except InstallationError:
        now = None
        unread.append("the version that is there now")
    versions = []
    for (_, new, at, by, action), after in zip(changes, [*changes[1:], None]):
        stood = now if after is None else after[0]
        versions.append(Version(new, at, None if after is None else after[2], by, action, stood not in (None, new)))
    try:
        record = read_update(installation)
        updates = () if record is None else (_update(record),)
    except (UpdateError, OSError, TypeError, KeyError, ValueError, OverflowError):
        updates = ()
        unread.append("the updater's record of its newest update")
    closed = _closed(installation.data_root / "state", unread)
    first = changes[0][0]
    return History(tuple(versions), now, first if first.strip("0") else None, updates, tuple(closed), tuple(unread))


def version_at(history: History, asked: str) -> tuple[str, Version]:
    """*asked* as an ``instant_key``, and the version that was there then. It refuses what ``task list --as-of`` refuses, in
    the same words, and a time for which the lines do not name one version."""
    moment = instant_key(asked)
    if moment is None:
        raise HistoryError("invalid_argument", "--as-of needs a time with its zone, such as 2026-12-23T00:00:00+01:00")
    if moment < history.starts:
        raise HistoryError("invalid_argument",
                           f"this computer's record starts at {history.starts}: --as-of needs a time from then on")
    if moment > instant_key(datetime.now(timezone.utc).isoformat()):
        raise HistoryError("invalid_argument", "--as-of needs a time that has passed")
    fits = []
    for place, one in enumerate(history.versions):
        began = _key(one.since)
        # The next line, or where the clock went back a later one: nothing says which of the two times is wrong.
        ended = next((at for after in history.versions[place + 1:] if (at := _key(after.since)) >= began), None)
        if began <= moment and (ended is None or moment < ended):
            fits.append(one)
    if len(fits) == 1 and not fits[0].lines_missing:
        return moment, fits[0]
    if len(fits) == 1:
        why = f"lines are missing in Git's log after {fits[0].since}"
    else:
        why = "the clock of this computer went back, so more than one fits"
    raise HistoryError("conflict", f"the record does not name one version for that time: {why}")


def update_at(history: History, moment: str) -> dict | bool | None:
    """The update that was at work at *moment*. False when none was, None when that is not on record: the updater keeps only
    its newest update, and an earlier one can have changed settings without a new version."""
    newest = history.updates[0] if history.updates else None
    if newest is None or newest["started"] is None or moment < _key(newest["started"]):
        return None
    if newest["ended"] is None:
        return newest if newest["result"] == "unfinished" else None
    return newest if moment <= _key(newest["ended"]) else False
