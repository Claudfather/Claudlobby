"""Which version of Claudlobby this computer had at which time (#2811).

Git writes one line into the log of the installation's checkout each time the version there changes. This joins those lines
with what the updater keeps: its record of the newest update, a small file of each update before it, and the updates that were
closed. It changes nothing, starts no Git command that writes, and does not need the Plane. Like every command it holds the
shared runtime lock while it runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re

from .git_update import UpdateError, _read_closed, ended_update, read_update
from .standalone.installation import InstallationError, checkout_revision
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
    updates: tuple[dict, ...]      # the newest first
    updates_since: str | None      # from this moment on every update is on record with its times. None: from no moment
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


def _update(kept: dict) -> dict:
    """An ``ended_update`` with its times as text."""
    if any(type(kept[key]) is not str for key in ("request_id", "from", "to", "result")):
        raise ValueError
    return {**{key: kept[key] for key in ("request_id", "from", "to")},
            **{key: None if kept[key] is None else _utc(kept[key]) for key in ("started", "ended")}, "result": kept["result"]}


def _earlier(state, newest: str | None) -> tuple[list[dict], int]:
    """The updates before the ``newest``, the newest first, and how many cannot be read. The updater writes the file of an
    update when the next one begins. When that one is closed again, the update stands on record beside its own file."""
    kept, broken = [], 0
    for path in (state / "ended-updates").glob("*.json"):
        try:
            one = _update(json.loads(path.read_bytes()))
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            broken += 1
            continue
        if one["request_id"] != newest:
            kept.append(one)
    return sorted(kept, key=lambda one: one["ended"] or one["started"] or "", reverse=True), broken


def _complete_since(updates) -> str | None:
    """The start of the oldest update up to which each one, from the newest on, has its times and starts from the version the
    one before it ended with. Where it does not, something between the two is missing: a change by hand, or an update whose
    times an older updater did not keep."""
    since = None
    for one, after in zip(updates, (None, *updates)):
        if after is not None and after["from"] != one["to"]:
            break
        if one["started"] is None and one["result"] in ("refused", "unfinished"):
            continue  # it has stopped no bot
        if one["started"] is None or one["ended"] is None and one["result"] != "unfinished":
            break
        since = one["started"]
    return since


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
    state, known = installation.data_root / "state", True
    try:
        record = read_update(installation)
        newest = [] if record is None else [_update(ended_update(record))]
    except (UpdateError, OSError, TypeError, KeyError, ValueError, OverflowError):
        newest, known = [], False
        unread.append("the updater's record of its newest update")
    earlier, broken = _earlier(state, newest[0]["request_id"] if newest else None)
    if broken:
        unread.append(f"{broken} of the updates that have ended")
    updates = (*newest, *earlier)
    since = _complete_since(newest if broken else updates) if known else None
    closed = _closed(state, unread)
    first = changes[0][0]
    return History(tuple(versions), now, first if first.strip("0") else None, updates, since, tuple(closed), tuple(unread))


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
    """The update that was at work at *moment*. False when none was, None when that is not on record: Git's lines alone do not
    say it, because an update can have changed settings without a new version."""
    for one in history.updates:
        if one["started"] is not None and moment >= _key(one["started"]) and (
                one["result"] == "unfinished" if one["ended"] is None else moment <= _key(one["ended"])):
            return one
    return False if history.updates_since is not None and moment >= _key(history.updates_since) else None
