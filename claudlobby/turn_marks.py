"""Whether a bot is in the middle of a step, and whether its last one ended on an error, from the
marks its own hooks leave and its screen.

turn-marker.sh and bot-vitals.sh keep the marks in ``<bot_dir>/data``: ``.turn-open`` is there
while a turn runs; ``.turn-input``, ``.last-tool-call`` and ``.turn-ended`` say by their time
when input last arrived, when a tool was last called and when a turn last ended. They change
as it happens, where a heartbeat is up to minutes behind.

The marks alone cannot show that nothing runs. A message queued behind a turn may start its own
without a new mark, another Stop hook can send a turn on after it was marked ended, and a second
Claude run in the bot's folder leaves the same marks. So "nothing runs" also takes a screen, seen
after the last turn ended, that shows an empty box and no turn.

``still_starting`` reads a mark of another kind, the one a start leaves until its own first
input is in. ``background_note`` words one: the work that still ran when a turn ended. Stdlib only,
Python 3.9: runtime scripts use this module too (compact-guard.py, turn-marker.sh).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

RUNNING, NONE, CANT_TELL = "running", "none", "cant_tell"
#: After any of these an input belongs to a step that is over: its end, a look that saw none, a start.
_STEP_OVER = (".turn-ended", ".last-no-turn", ".spawn")
#: Far longer than a start takes. lib-common.sh's bot_planned_restart gives an update's marker the same hour.
_START_COUNTS_S = 3600
#: The marks fleet-pulse.sh times a turn without a tool call from, by their names in its ``activity_stuck`` row.
_TIMED_FROM = {"last_tool_call_epoch": ".last-tool-call", "last_no_turn_epoch": ".last-no-turn",
               "observed_since_epoch": ".observed-since", "spawn_epoch": ".spawn"}

_COLOUR = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
#: The signs of a turn lib-common.sh's pane_is_busy has built in, taken wider: any words
#: before the ellipsis, since a line that only looks like one costs a "can't tell". Not a line that begins
#: with a frame, a bar or the sign of a tool's output (``│ ├ ▎ ⎿``): Claude Code never draws a turn's own line
#: that way, and one that was cut off with an ellipsis stays on the screen long after its turn.
_TURN = re.compile(r"[Ee]sc to int|^[^\S\n]*(?:(?![─-▟⎿])[^\x00-\x7f]|\*) +\S.*…(?: \(|\s*$)", re.M)
_PROMPT = re.compile(r"\s*[❯>](?:\s+(.*))?$")
_HINT = re.compile(r'Try ".*"$|(?:Resend your|Send a) message to try again$')
#: The errors that have alerts of their own: a usage limit, and a sign-in Claude refused.
_TOLD_ELSEWHERE = ("rate_limit", "authentication_failed")
#: How long after its end a failed turn is news: a manager at its own usage limit takes no line
#: for hours. Later the plane's row says it.
_NEWS_S = 24 * 3600
#: The background work that ends with the session for good: a command and a monitor. A cloud session goes on, a
#: workflow can go on by itself, and a helper's own tool calls leave the marks of an open turn.
_ENDS_WITH_THE_SESSION = ("shell", "monitor")


def turn_marks(bot_dir: Path) -> tuple[str, float]:
    """``(running, <epoch input last reached this turn>)``, ``(cant_tell, 0)``, or ``(none, <epoch
    the last turn ended>)`` when the marks say it ended with nothing after it. An Escape pressed in
    the bot's own window ends a turn and leaves ``.turn-open``, so that bot reads ``running`` until
    its next turn ends."""
    data = Path(bot_dir) / "data"

    def changed(name):
        try:
            return (data / name).stat().st_mtime
        except FileNotFoundError:
            return None

    try:
        if changed(".turn-open") is not None:
            return RUNNING, _input_reached(changed)
        ended = changed(".turn-ended")
        later = [when for name in (".turn-input", ".last-tool-call") if (when := changed(name)) is not None]
    except OSError:
        return CANT_TELL, 0
    return (NONE, ended) if ended is not None and ended >= max(later, default=0) else (CANT_TELL, 0)


def _input_reached(changed) -> float:
    """When input last reached the turn that is open now, by ``changed``, which gives a mark's time. 0
    when nobody can say, and when the newest input came before a sign that its turn was over: work
    that ran on in the background can begin a turn, and a message queued behind the last one is
    marked before its end."""
    try:
        came = changed(".turn-input")
        over = [when for name in _STEP_OVER if (when := changed(name)) is not None]
    except OSError:
        return 0
    return came if came is not None and came > max(over, default=0) else 0


def last_turn(bot_dir: Path, now: float) -> tuple[float, str] | None:
    """``(<epoch it ended>, <error>)`` for a bot whose newest turn ended on an error with nothing
    after it, the error "" when it ended normally. None when neither is there to say: a turn runs
    or may run, the error has an alert of its own, it is no news any more, or ``.turn-ended`` holds
    no line of turn-marker.sh's: ``Stop``, or ``StopFailure <error>``."""
    said, ended = turn_marks(bot_dir)
    if said != NONE:
        return None
    try:
        event, _, error = (Path(bot_dir) / "data/.turn-ended").read_text().strip().partition(" ")
    except (OSError, ValueError):
        return None
    if event == "Stop":
        return ended, ""
    ours = event == "StopFailure" and error and error not in _TOLD_ELSEWHERE
    return (ended, error) if ours and now - ended <= _NEWS_S else None


def quiet_since(bot_dir: Path, verdict: dict) -> int | None:
    """Since when a bot is quiet in the middle of its turn, by ``verdict``, the data of the newest
    ``activity_stuck`` row about it. When a turn is quiet for too long is fleet-pulse.sh's to say, by its
    own limit. This only asks whether what it said still stands: until the turn ends, or one of the marks it was
    judged by changes, with a tool call, a look that saw no turn, a new session. None when one can't be read too."""
    if turn_marks(bot_dir)[0] == NONE:
        return None
    marks = {}
    for key, name in _TIMED_FROM.items():
        try:
            marks[key] = (Path(bot_dir) / "data" / name).stat().st_mtime_ns // 10**9  # whole seconds, as in the row
        except FileNotFoundError:
            marks[key] = None
        except OSError:
            return None
        if marks[key] != verdict.get(key):
            return None
    return max((at for at in marks.values() if at is not None), default=None)


def shows_no_turn(screen: str) -> bool:
    """Does a bot's whole screen show an empty box, and no turn? The box is the last prompt on it,
    with its rule right under it, holding nothing or one of Claude Code's own hints. A menu, typed
    text and a screen this cannot read are all False."""
    lines = _COLOUR.sub("", screen).splitlines()
    prompts = [(at, found[1] or "") for at, line in enumerate(lines) if (found := _PROMPT.match(line))]
    if not prompts or _TURN.search("\n".join(lines)):
        return False
    at, held = prompts[-1]
    return lines[at + 1:at + 2] != [] and lines[at + 1].lstrip().startswith("─") and (
        not held.strip() or bool(_HINT.match(held.strip())))


def step(marks: tuple[str, float], pane: dict, now: float) -> str:
    """``running``, ``none`` or ``cant_tell`` for a bot, from its marks and the live poll's pane."""
    said, ended = marks
    if pane.get("status") == "down":  # crashed in a step, or a look that failed
        return CANT_TELL
    if said != NONE:
        return said
    return NONE if pane.get("no_turn") and now - pane["captured_ago_s"] > ended else CANT_TELL


def still_starting(root: Path, socket: str, session: str) -> bool:
    """Does a start still have its own first input to type, the resume command and the startup prompt?

    start-bot.sh names its process in this file from before a new session exists until both are in.
    A start that died before it could remove the file counts for nothing. Another process can have its ID later,
    so the file counts for ``_START_COUNTS_S`` at most. It stays as it is: the next start reads from it that this
    one was cut off."""
    try:
        with open(root / "state/pane-send" / f"{socket}--{session}.starting") as mark:
            process = int(mark.read())
            # After the ID, and from the same open file: a start's ID never goes with an older mark's time.
            age = time.time_ns() - os.fstat(mark.fileno()).st_mtime_ns
        os.kill(process, 0)
    except (OSError, ValueError):
        return False
    return 0 <= age < _START_COUNTS_S * 10**9


def _one_line(said: object) -> str:
    """``said`` without control characters, on one line. "" for anything but text."""
    text = said if isinstance(said, str) else ""
    return " ".join("".join(char for char in text if char.isprintable() or char.isspace()).split())


def _up_to_a_cut(text: str) -> str:
    """``text`` up to where it was cut: at Claude Code's mark "… [+N chars]", or at a last ellipsis."""
    return re.sub(r"(?:… ?\[\+.*|…|\.\.\.)$", "", text).rstrip()


def _own_description(job: dict) -> str:
    """The bot's own description of a job on one line, "" for a job without one of its own."""
    said = _one_line(job.get("description"))
    if job["type"] == "monitor" and "command" not in job:  # it listens to a server and runs no command
        return said
    start, command = _up_to_a_cut(said), _up_to_a_cut(_one_line(job.get("command")))
    return "" if command.startswith(start) or start.startswith(command) else said


def background_note(stop_input: bytes) -> str:
    """What still runs in the background when a turn ends, from the input of its Stop hook: a line
    ``background``, the number of jobs, and in one line the first three by their kind and the bot's own
    description; a job without a description of its own is named by its kind. "" when none runs.
    Never the command, which can hold a key. An input in another form than the documented one raises,
    and the hook then leaves no note."""
    names = []
    for job in json.loads(stop_input)["background_tasks"]:
        if job["type"] not in _ENDS_WITH_THE_SESSION:
            continue
        said = _own_description(job).replace('"', "'")
        short = said if len(said) <= 80 else said[:79] + "…"
        names.append(f'{job["type"]} "{short}"' if said else f'{job["type"]} (no description)')
    if len(names) > 3:
        return f"background\n{len(names)}\n{'; '.join(names[:3])}; and {len(names) - 3} more\n"
    return f"background\n{len(names)}\n{'; '.join(names)}\n" if names else ""


if __name__ == "__main__":  # turn-marker.sh, at the end of a turn that left work running
    sys.stdout.buffer.write(background_note(sys.stdin.buffer.read()).encode())
