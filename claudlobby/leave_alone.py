"""A note that nothing restarts or stops a bot for some hours, so that somebody can look at it (#4075).

One JSON line, keys sorted, in ``<bot_dir>/data/.leave-alone``. It protects one session: it is over at its end, or
as soon as the bot has a new session (``start-bot.sh`` writes ``data/.spawn`` at every start), so nothing has to
clear it, and it counts for 72 hours from the time of its file at most. Anything else in its place counts as a note
that can't be read, for those 72 hours. One whose reason breaks the rules can't be read either, but counts until its
own end; with an empty reason, for the 72 hours.
The scripts read the same line in ``bot_left_alone`` (lib-common.sh). Both compare times in whole seconds.

As with a stop and a team's pause, a person's word outranks a bot's.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import stat
import time

from .shown_text import has_hidden, something_to_see
from .stop_record import write_line
from .stop_request import _is_bot, iso

RECORD_NAME = ".leave-alone"
DEFAULT, LONGEST_S = "4h", 72 * 3600
_REASON_MAX = 200
#: The one line that ``leave`` writes. ``_LEAVE_ALONE_LINE`` in lib-common.sh is the same pattern.
_LINE = re.compile(
    rb'\{"by": "[A-Za-z0-9:/._@-]{1,128}", "reason": "([] !#-[^-~]|\\["\\bfnrt]|\\u[0-9a-f]{4})+", '
    rb'"set_at": "([0-9TZ:-]{20})", "set_epoch": ([1-9][0-9]{0,10}), '
    rb'"until": "([0-9TZ:-]{20})", "until_epoch": ([1-9][0-9]{0,10})\}' b"\n")
_TIME = re.compile(r"([1-9][0-9]{0,4})([mhd])")
_UNIT_S = {"m": 60, "h": 3600, "d": 86400}


class LeaveAloneError(ValueError):
    pass


class LeaveAloneInputError(LeaveAloneError):
    """What was asked for is no note: its reason or its time."""


@dataclass(frozen=True)
class Note:
    """A note that stands. ``by``, ``reason`` and ``set_at`` are None for one that can't be read."""

    until: int
    by: str | None = None
    reason: str | None = None
    set_at: int | None = None

    @property
    def end(self) -> str:
        return iso(self.until * 10**9)

    @property
    def since(self) -> str | None:
        return None if self.set_at is None else iso(self.set_at * 10**9)

    def line(self, bot: str, *, gone: bool = False) -> str:
        """What a view says of it, after the bot's name; ``gone`` when the bot has no session."""
        return said(**self.data(), gone=gone) + (
            f" To take it away, run bot leave-alone {bot} --end." if self.by is None else "")

    def refusal(self, bot: str, done: str) -> str:
        """Why a command did not do it; ``done`` is ``restarted``, ``started``, ``stopped`` or ``compacted``."""
        return refusal(bot, done, **self.data())

    def data(self) -> dict:
        """What an answer in JSON says of it."""
        return {"until": self.end, "by": self.by, "reason": self.reason}

    def way_on(self, bot: str, by: str) -> str:
        """What whoever asked can do about it."""
        if not _may_change(self, by):
            return "only a person can take this note away"
        if _is_bot(by) and by.endswith(f"/{bot}"):
            return "your team's manager or a person can take this note away"
        return f"to do it anyway, take the note away first: bot leave-alone {bot} --end"


def refusal(bot: str, done: str, *, until: str, by: str | None, reason: str | None) -> str:
    if by is None:
        return (f"a note to leave {bot} alone is on record but can't be read; it counts until {until}, "
                f"so it was not {done}")
    return f"{bot} is left alone until {until} (set by {by}: {reason}), so it was not {done}"


def seconds(text: str) -> int:
    """``--for``, in seconds."""
    match = _TIME.fullmatch(text)
    time_s = int(match[1]) * _UNIT_S[match[2]] if match else 0
    if not 0 < time_s <= LONGEST_S:
        raise LeaveAloneInputError("--for takes a time from 1m to 72h, such as 30m, 4h or 3d")
    return time_s


def standing(bot_dir: Path, *, now: float | None = None) -> Note | None:
    """The note that stands for this bot."""
    now = time.time() if now is None else now
    path = _path(bot_dir)
    try:
        written = path.lstat()
    except OSError:
        return None
    try:
        if _second((path.parent / ".spawn").lstat()) > _second(written):
            return None
    except OSError:
        pass
    latest = _second(written) + LONGEST_S
    note = _read(path) or Note(until=latest)
    if note.until > latest + 1:  # a second more: the time of a file can lag a moment behind the clock
        note = replace(note, until=latest)
    return note if now < note.until else None


def leave(bot_dir: Path, *, by: str, reason: str, seconds: int, now: float | None = None) -> Note:
    """Set the note, or change the one that stands."""
    if not _is_a_reason(reason):
        raise LeaveAloneInputError(f"--reason must be one line of 1 to {_REASON_MAX} characters that can be seen")
    now = int(time.time() if now is None else now)
    _refuse_a_bot(standing(bot_dir), by)
    path = _path(bot_dir)
    if path.is_dir() and not path.is_symlink():  # any other thing is replaced
        _remove(path)
    note = Note(until=now + seconds, by=by, reason=reason, set_at=now)
    write_line(bot_dir, RECORD_NAME, _record(note))
    return note


def end(bot_dir: Path, *, by: str) -> Note | None:
    """Take the note away, and return the one that stood. One that is over is removed too."""
    note = standing(bot_dir)
    _refuse_a_bot(note, by)
    _remove(_path(bot_dir))
    return note


def said(*, until: str, by: str | None, reason: str | None, gone: bool = False) -> str:
    """A note in words, from what ``Note.data`` says of it. ``fleet status`` and a manager's brief both have these."""
    if by is None:
        return f"a note to leave it alone is on record but can't be read; it counts until {until}."
    words = f"left alone until {until} (set by {by}): {reason}"
    return words if not gone else (f"{words.removesuffix('.')}. Its session is gone, and keepalive does not bring it "
                                   "back before then.")


def _path(bot_dir: Path) -> Path:
    return Path(bot_dir) / "data" / RECORD_NAME


def _second(info: os.stat_result) -> int:
    return info.st_mtime_ns // 10**9


def _record(note: Note) -> dict:
    return {"by": note.by, "reason": note.reason, "set_at": note.since, "set_epoch": note.set_at,
            "until": note.end, "until_epoch": note.until}


def _is_a_reason(text: str) -> bool:
    """One line, not too long, with something to see and nothing hidden."""
    return 0 < len(text) <= _REASON_MAX and not has_hidden(text) and something_to_see(text)


def _read(path: Path) -> Note | None:
    """None for anything but the line that ``leave`` writes. With a reason that ``leave`` would refuse only the end
    counts, which ``bot_left_alone`` reads too."""
    from .supervision_inventory import InventoryError, read_bounded_regular

    try:
        _, raw = read_bounded_regular(path, 16384)
    except (OSError, InventoryError):
        return None
    if not _LINE.fullmatch(raw):
        return None
    held = json.loads(raw)
    note = Note(until=held["until_epoch"], by=held["by"], reason=held["reason"], set_at=held["set_epoch"])
    if not 0 < note.until - note.set_at <= LONGEST_S or held != _record(note):  # its times as text are the same times
        return None
    return note if _is_a_reason(note.reason) else Note(until=note.until)


def _may_change(note: Note, by: str) -> bool:
    return not _is_bot(by) or note.by is not None and _is_bot(note.by)


def _refuse_a_bot(note: Note | None, by: str) -> None:
    if note is not None and not _may_change(note, by):
        raise LeaveAloneError(
            "a person set this note, so a bot can't change it or take it away" if note.by is not None else
            "the note can't be read, and it may be a person's, so a bot can't change it or take it away")


def _remove(path: Path) -> None:
    try:
        if stat.S_ISDIR(path.lstat().st_mode):
            path.rmdir()
        else:
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LeaveAloneError(f"data/{path.name} in the bot's folder can't be removed; "
                              "move it away by hand, then try again") from exc
