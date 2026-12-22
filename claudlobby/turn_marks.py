"""Whether a bot is in the middle of a step, from the marks its own hooks leave and its screen.

turn-marker.sh and bot-vitals.sh keep the marks in ``<bot_dir>/data``: ``.turn-open`` is there
while a turn runs; ``.turn-input``, ``.last-tool-call`` and ``.turn-ended`` say by their time
when input last arrived, when a tool was last called and when a turn last ended. They change
as it happens, where a heartbeat is up to minutes behind.

The marks alone cannot show that nothing runs. A message queued behind a turn may start its own
without a new mark, another Stop hook can send a turn on after it was marked ended, and a second
Claude run in the bot's folder leaves the same marks. So "nothing runs" also takes a screen, seen
after the last turn ended, that shows a prompt and no turn.
"""
from __future__ import annotations

from pathlib import Path
import re

RUNNING, NONE, CANT_TELL = "running", "none", "cant_tell"

_COLOUR = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_PROMPT = re.compile(r"^\s*[❯>]", re.M)
#: The signs of a turn that lib-common.sh's pane_is_busy knows, and a message waiting behind one.
_TURN = re.compile(r"[Ee]sc to interrupt|Press up to edit queued messages|^[^\x00-\x7f] +[A-Z][^ (\n]*…(?: \(|\s*$)", re.M)


def turn_marks(bot_dir: Path) -> tuple[str, float]:
    """``(running, 0)``, ``(cant_tell, 0)``, or ``(none, <epoch the last turn ended>)`` when the
    marks say it ended with nothing after it. An Escape pressed in the bot's own window ends a
    turn and leaves ``.turn-open``, so that bot reads ``running`` until its next turn ends."""
    data = Path(bot_dir) / "data"

    def changed(name):
        try:
            return (data / name).stat().st_mtime
        except FileNotFoundError:
            return None

    try:
        if changed(".turn-open") is not None:
            return RUNNING, 0
        ended = changed(".turn-ended")
        later = [when for name in (".turn-input", ".last-tool-call") if (when := changed(name)) is not None]
    except OSError:
        return CANT_TELL, 0
    return (NONE, ended) if ended is not None and ended >= max(later, default=0) else (CANT_TELL, 0)


def shows_no_turn(screen: str) -> bool:
    """Does the bot's screen show its prompt, and no turn? One that shows neither is no answer."""
    text = _COLOUR.sub("", screen)
    return bool(_PROMPT.search(text)) and not _TURN.search(text)


def step(marks: tuple[str, float], pane: dict, now: float) -> str:
    """``running``, ``none`` or ``cant_tell`` for a bot, from its marks and the live poll's pane."""
    said, ended = marks
    if said != NONE:
        return said
    seen = pane.get("captured_ago_s")
    after = pane.get("status") == "up" and seen is not None and now - seen > ended
    return NONE if after and shows_no_turn(pane.get("lines") or "") else CANT_TELL
