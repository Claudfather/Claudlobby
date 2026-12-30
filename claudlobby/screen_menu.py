"""Whether a menu or a question waits on a bot's screen, from the two times keepalive leaves in ``<bot_dir>/data/.menu``.

keepalive reads each screen about once a minute (``menu_look`` in keepalive.sh). It writes when that look was and since when
its looks have seen a menu or a question, or ``-``. Nothing else of the screen is kept, so nobody can say here which it is.
It counts once two looks in a row have seen one: a list that was just sent can look like one.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import time

from .stop_request import iso

#: An older look says nothing about now: the five minutes of lib-common.sh's _HELD_FRESH_S.
_RECENT_S = 300
_LINE = re.compile(rb"([0-9]{1,12}) (?:([0-9]{1,12})|-)\n")


@dataclass(frozen=True)
class Look:
    """The last look at a bot's screen."""
    #: When it was; None when no record says so.
    read_at: str | None = None
    #: Since when a menu or a question has been seen there; None when two looks in a row did not see one, or it is too old.
    menu_since: str | None = None
    recent: bool = False


def last_look(bot_dir: Path) -> Look:
    found = _LINE.fullmatch(_record(Path(bot_dir) / "data" / ".menu"))
    now = time.time()  # after the read: keepalive may have written meanwhile
    if found is None:
        return Look()
    at, since = int(found[1]), None if found[2] is None else int(found[2])
    if at > now or since is not None and since > at:
        return Look()
    recent = now - at <= _RECENT_S
    seen = recent and since is not None and since < at
    return Look(iso(at * 10**9), iso(since * 10**9) if seen else None, recent)


def _record(path: Path) -> bytes:
    """The line of a plain file; empty when there is none. A link is not followed, and a pipe can't stop it."""
    try:
        opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(opened, "rb") as handle:
            return handle.read(64) if stat.S_ISREG(os.fstat(opened).st_mode) else b""
    except OSError:
        return b""
