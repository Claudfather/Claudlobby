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

#: How long ``read`` may take over what a start takes, of all bots together. Each process that it starts for this
#: gets the time that is left as its limit, so it is ended then. Alone, each may take 30 seconds.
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


def _look_up(paths, program: str | None, limit: float) -> tuple[str | None, str | None]:
    """The release in the path of the program that a start takes, given the bot's ``CLAUDE_BIN``."""
    from . import nothing_to_do

    try:
        installation = paths.package.installation
        found = nothing_to_do._claude(paths.root, installation.directory if installation else "",
                                      paths.lib / "lib-common.sh", program or "", timeout=limit)
        if found is None:
            return None, NOT_FOUND
        named = _NAMED.findall(os.path.realpath(found))
    except Exception:  # a report for a person, as doctor's is: it never ends the read
        return None, NOT_LOOKED_UP
    return (named[-1], None) if named else (None, NOT_NAMED)


def _next_start(doctor, name, bot, paths, looked_up: dict, until: float) -> tuple[str | None, str | None]:
    """``(release, None)``, or ``(None, why)``. A look-up depends on the bot only through its program, so
    ``looked_up`` keeps one answer for each program, a failed one too. Nothing is asked after ``until``."""
    left = until - time.monotonic()
    if left <= 0:
        return None, NOT_LOOKED_UP
    try:
        program, known = doctor.program_of(name, bot, paths, timeout=left)
    except Exception:
        return None, NOT_LOOKED_UP
    if not known:
        return None, ONLY_ITS_SHELL
    if program not in looked_up:
        left = until - time.monotonic()
        if left <= 0:
            return None, NOT_LOOKED_UP
        looked_up[program] = _look_up(paths, program, left)
    return looked_up[program]


def read(fleet, paths, names: list[str]) -> dict[str, SessionRelease]:
    """Those of ``names`` that run Claude Code. What could not be read is None with its reason."""
    from . import nothing_to_do  # noqa: F401 (loaded here, so that loading it is no part of the limit)
    from .claude_doctor import ClaudeCode

    doctor = ClaudeCode(paths)
    looked_up: dict = {}
    until = time.monotonic() + LOOK_UP_SECS
    out = {}
    for name in names:
        bot = fleet.bots[name]
        if bot.agent_cli != "claude":
            continue
        next_start, next_reason = _next_start(doctor, name, bot, paths, looked_up, until)
        try:
            told, running = native_session.running_version(paths.bot_runtime(name))
            reason = None if told else GONE if told is False else NOT_TOLD
            change = _change(running, next_start) if running and next_start else None
        except Exception:  # one odd record never ends the read for the team
            running, reason, change = None, NOT_TOLD, None
        out[name] = SessionRelease(running, reason, next_start, next_reason, change)
    return out
