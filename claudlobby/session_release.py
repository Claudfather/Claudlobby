"""Which Claude Code release a bot's session runs, and which one a new start would take (#3262).

The running one is Claude Code's own record of the process (``native_session.running_version``, which ``host doctor``
reads too). The new start's is read out of the path a start would take: found by the rule a start uses
(``fleet_claude_path``), with the bot's ``CLAUDE_BIN`` as doctor reads it. Nothing here starts ``claude``, because
``fleet status`` is read often and must not wait on it; a path that names no release is "not known". Doctor, run by a
person, asks the program itself. What a start takes has one limit for the whole team (``LOOK_UP_SECS``).
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import claude_version, native_session

GONE = "its recorded process is gone"
NOT_TOLD = "Claude Code's record of the session cannot be read"
ONLY_ITS_SHELL = "only the bot's shell can say what a start takes"
NOT_FOUND = "no claude is found for a start"
NOT_NAMED = "the path a start takes names no release"
NOT_LOOKED_UP = "what a start takes could not be looked up"

#: How long ``read`` waits for what a start takes, of all bots together: a bot's settings and the search for a
#: program may each take 30 seconds, and the other looks of a status stop after 5 or 10.
LOOK_UP_SECS = 10

#: Where both installers keep a release: ``…/claude/versions/X.Y.Z``. Any other number in a path (the release of
#: Node in an npm install, say) is not Claude Code's.
_NAMED = re.compile(rf"/claude/versions/({claude_version.VERSION_PATTERN})(?=/|$)")


@dataclass(frozen=True)
class SessionRelease:
    running: str | None = None
    reason: str | None = None  # why running is None
    next_start: str | None = None
    next_reason: str | None = None  # why next_start is None
    change: str | None = None  # next_start beside running: "newer", "older" or "same"; None unless both are known


def _change(running: str, next_start: str) -> str:
    old, new = ([int(part) for part in release.split(".")] for release in (running, next_start))
    return "newer" if new > old else "older" if new < old else "same"


def _look_up(paths, program: str | None) -> tuple[str | None, str | None]:
    """The release in the path of the program that a start takes, given the bot's ``CLAUDE_BIN``."""
    from . import nothing_to_do

    try:
        installation = paths.package.installation
        found = nothing_to_do._claude(paths.root, installation.directory if installation else "",
                                      paths.lib / "lib-common.sh", program or "")
        if found is None:
            return None, NOT_FOUND
        named = _NAMED.findall(os.path.realpath(found))
    except Exception:  # a report for a person, as doctor's is: it never ends the read
        return None, NOT_LOOKED_UP
    return (named[-1], None) if named else (None, NOT_NAMED)


def _next_start(doctor, name, bot, paths, looked_up: dict) -> tuple[str | None, str | None]:
    """``(release, None)``, or ``(None, why)``. A look-up depends on the bot only through its program, so
    ``looked_up`` keeps one answer for each program, a failed one too."""
    try:
        program, known = doctor.program_of(name, bot, paths)
    except Exception:
        return None, NOT_LOOKED_UP
    if not known:
        return None, ONLY_ITS_SHELL
    if program not in looked_up:
        looked_up[program] = _look_up(paths, program)
    return looked_up[program]


def _next_starts(doctor, fleet, paths, names: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """The next start of those of ``names`` that were answered within ``LOOK_UP_SECS``; after it no other bot is
    asked about. A look-up under way then is left behind, to end by its own limit."""
    found: dict = {}
    looked_up: dict = {}
    until = time.monotonic() + LOOK_UP_SECS

    def look():
        for name in names:
            if time.monotonic() >= until:
                return
            found[name] = _next_start(doctor, name, fleet.bots[name], paths, looked_up)

    asking = threading.Thread(target=look, name="session-release", daemon=True)  # daemon: no exit waits for it
    asking.start()
    asking.join(LOOK_UP_SECS)
    return found.copy()


def read(fleet, paths, names: list[str]) -> dict[str, SessionRelease]:
    """Those of ``names`` that run Claude Code. What could not be read is None with its reason."""
    from . import nothing_to_do  # noqa: F401 (loaded here, so that loading it is not part of the limit)
    from .claude_doctor import ClaudeCode

    names = [name for name in names if fleet.bots[name].agent_cli == "claude"]
    next_starts = _next_starts(ClaudeCode(paths), fleet, paths, names)
    out = {}
    for name in names:
        next_start, next_reason = next_starts.get(name, (None, NOT_LOOKED_UP))
        try:
            told, running = native_session.running_version(paths.bot_runtime(name))
            reason = None if told else GONE if told is False else NOT_TOLD
            change = _change(running, next_start) if running and next_start else None
        except Exception:  # one odd record never ends the read for the team
            running, reason, change = None, NOT_TOLD, None
        out[name] = SessionRelease(running, reason, next_start, next_reason, change)
    return out
