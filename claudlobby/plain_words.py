"""Text people and bots wrote, on a terminal: nothing in it may act on the screen or turn its direction."""

from __future__ import annotations

import json
import re
from datetime import datetime

#: Control characters, line and paragraph separators, and the characters that turn a text's direction.
ACTS_ON_SCREEN = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]")


def visible(text: str | None) -> str:
    """``text`` on one line, with each of those characters written out (``\\n``, ``\\u001b``)."""
    return ACTS_ON_SCREEN.sub(lambda found: json.dumps(found[0])[1:-1] if found[0] < "\x7f"
                              else f"\\u{ord(found[0]):04x}", text or "")


def visible_lines(text: str) -> str:
    """``text`` as `visible` writes it, but on its own lines: line feeds and tabs stay."""
    return re.sub(r"[^\n\t]+", lambda part: visible(part[0]), text)


def local_zone():
    """The computer's time zone, which timers run on. Not this process's `TZ`."""
    from zoneinfo import ZoneInfo  # most callers only want `visible`

    with open("/etc/localtime", "rb") as handle:
        return ZoneInfo.from_file(handle)


def when(moment: datetime, zone) -> str:
    """A time as a person reads it, to the minute, with the zone's name."""
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
