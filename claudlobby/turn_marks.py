"""Whether a bot is in the middle of a step, from the marks its own hooks leave.

turn-marker.sh and bot-vitals.sh keep these in ``<bot_dir>/data``: ``.turn-open`` is there
while a turn runs; ``.turn-input``, ``.last-tool-call`` and ``.turn-ended`` say by their time
when input last arrived, when a tool was last called and when a turn last ended. They change
as it happens, where a heartbeat is up to minutes behind.
"""
from __future__ import annotations

from pathlib import Path

RUNNING, NONE, CANT_TELL = "running", "none", "cant_tell"


def step(bot_dir: Path) -> str:
    """``running``, ``none``, or ``cant_tell``. ``none`` needs a turn that is known to have
    ended with nothing after it: a bot with no marks, or whose last turn was cut off, is
    ``cant_tell``. An Escape pressed in the bot's own window ends a turn and leaves
    ``.turn-open``, so that bot reads ``running`` until its next turn ends."""
    data = Path(bot_dir) / "data"

    def changed(name):
        try:
            return (data / name).stat().st_mtime_ns
        except FileNotFoundError:
            return None

    try:
        if changed(".turn-open") is not None:
            return RUNNING
        ended = changed(".turn-ended")
        later = [when for name in (".turn-input", ".last-tool-call") if (when := changed(name)) is not None]
    except OSError:
        return CANT_TELL
    return NONE if ended is not None and ended >= max(later, default=0) else CANT_TELL
