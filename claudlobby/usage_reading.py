"""A weekly-limit reading that a person writes down once, and every manager on the computer sees with its age (#2461).

It is what somebody read, where and when. Nobody asks the provider for it, no sign-in is read, and nothing is worked
out ahead: a figure only gets older, and once its week is over it is not shown any more.

Each reading is one ``usage_reading`` event of no team, because all teams on the computer can use the same login. For
each login the one that was written last stands, so a typing mistake is put right by writing again. The time of writing
decides and not the time of arrival, because a reading can wait in the queue while the record is away. The readings hang
on the record's stand-in for no team, so a brief finds them without going through the computer's other events.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

_WEEK = timedelta(days=7)
#: How long a reading is spoken of. After its week this says only that the week has started again.
_SPOKEN_OF = timedelta(days=14)
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d)")
_LOGIN = re.compile(r"[A-Za-z0-9_-]{1,32}")
#: A clock is corrected by a moment now and then, and a brief counts in whole seconds. More than this is another time.
_CLOCK_SLACK = timedelta(minutes=1)
#: The record's stand-in for what belongs to no team. It is in no list of computers, and lists of teams leave it out.
_NO_TEAM = "_host"
_READINGS_SQL = ("SELECT detail FROM events INDEXED BY idx_events_subject"
                 " WHERE kind = 'system' AND subject_uid = ? AND event = 'usage_reading' ORDER BY ingest_seq")


class UsageReadingInputError(ValueError):
    """What was typed is no reading."""


class UsageReadingError(RuntimeError):
    """A reading was not written down, or cannot be read. ``code`` is the public error code."""

    def __init__(self, message: str, code: str = "unavailable"):
        super().__init__(message)
        self.code = code


def _instant(name: str, text: str) -> datetime:
    if _TIME.fullmatch(text):
        with suppress(ValueError, OverflowError):
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    raise UsageReadingInputError(f"{name} needs a date, a time and its zone, for example 2026-01-05T08:31+01:00")


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(used: object, source: object, login: object) -> None:
    """What a figure, a source and a login may be, in what a person types and in any writer's event."""
    if type(used) is not int or not 0 <= used <= 100:
        raise UsageReadingInputError("--used is a whole number from 0 to 100")
    if not isinstance(source, str) or not source or len(source) > 80 or not source.isprintable() or "@" in source:
        raise UsageReadingInputError("--source is one line of at most 80 characters that says where you read it, "
                                     "without an address")
    if login is not None and not (isinstance(login, str) and _LOGIN.fullmatch(login)):
        raise UsageReadingInputError("--login is a short label of your own: at most 32 letters, digits, - and _")


def _checked(now: datetime, used: int, source: str, read_at: str | None, resets_at: str | None,
             login: str | None) -> dict:
    """What a person typed, as the event keeps it."""
    source = source.strip()
    _check(used, source, login)
    read = now if read_at is None else _instant("--read-at", read_at)
    if read > now:
        raise UsageReadingInputError("--read-at is in the future")
    if read <= now - _WEEK:
        raise UsageReadingInputError("--read-at is a week ago or longer, so that week is over")
    resets = None if resets_at is None else _instant("--resets-at", resets_at)
    if resets is not None and not read < resets <= read + _WEEK:
        raise UsageReadingInputError("--resets-at is when the week starts again: after the reading and at most "
                                     "7 days later")
    return {"login": login, "used_percent": used, "source": source, "read_at": _stamp(read),
            "resets_at": None if resets is None else _stamp(resets),
            "written_at": now.isoformat(timespec="microseconds"), "by": "operator"}


def _standing(data: dict, now: datetime) -> dict:
    """An event's reading as it stands at ``now``. Once its week is over it has no figure, so nobody can take it for a
    current one. It has none and no age either when it is dated ahead of the clock: one of the two times is wrong."""
    read = _instant("read_at", data["read_at"])
    over = now >= (read + _WEEK if data["resets_at"] is None else _instant("resets_at", data["resets_at"]))
    ahead = max(read, datetime.fromisoformat(data["written_at"])) > now + _CLOCK_SLACK
    return {"login": data["login"], "used_percent": None if over or ahead else data["used_percent"],
            "read_at": data["read_at"], "age_secs": None if ahead else max(0, int((now - read).total_seconds())),
            "source": data["source"], "by": data["by"], "resets_at": data["resets_at"],
            "week_over": over and not ahead, "dated_ahead": ahead}


def usage_readings(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """The reading that stands for each login, on a connection the caller holds. Raises ``sqlite3.Error`` or
    ``RuntimeError`` when the Plane cannot answer."""
    from .plane.identity import lookup
    from .plane.schema_state import require_current_schema

    require_current_schema(conn)
    subject = lookup(conn, "fleet", _NO_TEAM)
    last = {}
    for (detail,) in conn.execute(_READINGS_SQL, (subject,)).fetchall() if subject else ():
        with suppress(ValueError, KeyError, TypeError, OverflowError):  # another writer's event can be anything
            data = json.loads(detail)["data"]
            _check(data["used_percent"], data["source"], login := data["login"])
            reading = _standing(data, now)
            # One dated ahead of the clock gives way to any other: else a clock that was wrong once hides them all.
            rank = not reading["dated_ahead"], datetime.fromisoformat(data["written_at"])
            if data["by"] == "operator" and (login not in last or rank >= last[login][0]):
                last[login] = rank, reading
    readings = [last[login][1] for login in sorted(last, key=lambda login: login or "")]
    return [one for one in readings if one["dated_ahead"] or one["age_secs"] < _SPOKEN_OF.total_seconds()]


def read_usage_readings(root: Path, now: datetime) -> list[dict]:
    """``usage_readings`` on a connection of its own."""
    from .plane.db import open_ro

    conn, why = open_ro(root)
    if conn is None:
        raise UsageReadingError(why or "the Plane cannot be opened")
    try:
        return usage_readings(conn, now)
    except (sqlite3.Error, RuntimeError) as exc:
        raise UsageReadingError(f"the Plane cannot be read: {exc}") from exc
    finally:
        conn.close()


def record_usage_reading(root: Path, now: datetime, *, used: int, source: str, read_at: str | None = None,
                         resets_at: str | None = None, login: str | None = None) -> dict:
    """Write one reading down for a person at this computer. Returns it, the one it replaces and whether the shared
    record has it by now."""
    from .operation_context import is_generated_caller
    from .plane import emit_api
    from .plane.fleet_events import fleet_event_request
    from .runtime_admission import RuntimeIdentity, mutation_admission

    if is_generated_caller():
        raise UsageReadingError("only a person at this computer may write down a usage reading", "conflict")
    data = _checked(now, used, source, read_at, resets_at, login)
    with mutation_admission(root, identity=RuntimeIdentity.current(),
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")):
        replaces = None
        with suppress(UsageReadingError):  # the new one is written down all the same
            replaces = next((one for one in read_usage_readings(root, now) if one["login"] == login), None)
        try:
            status = emit_api.emit_batch(root, [fleet_event_request(
                "usage_reading", fleet=_NO_TEAM, subject_kind="fleet", subject=_NO_TEAM, source="usage-reading",
                key=str(uuid4()), occurred_at=data["read_at"], data=data)])[0].status
        except Exception as exc:
            raise UsageReadingError(f"the shared record did not take the reading: {exc}", "recording_degraded") from exc
    return {"reading": _standing(data, now), "replaces": replaces,
            "recording": "queued" if status == "spooled" else "committed"}


def reading_line(reading: dict) -> str:
    """A standing reading in one line: the figure, how old it is and where it was read."""
    from .uptime import _fmt_duration

    age = reading["age_secs"]
    if reading["dated_ahead"]:
        said = f"no figure: the last reading is dated later than this computer's clock ({reading['source']})"
    else:
        read = "read just now" if age < 60 else f"read {_fmt_duration(age)} ago"
        said = (f"the week has started again since the last reading ({read}, {reading['source']})"
                if reading["week_over"] else f"week {reading['used_percent']} % used, {read} ({reading['source']})")
    return f"login {reading['login']}: {said}" if reading["login"] else said
