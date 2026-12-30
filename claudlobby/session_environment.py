"""The variables a running bot's Claude was started with (#3401).

What a bot runs with is looked at here, and not worked out from its files, their times and the rules of
two shells. ``start-bot.sh`` ends in ``exec claude``, so the process in the session's pane is Claude, and
every connector it starts has these variables. Two things are not in them: a value that a connector file
(``.mcp.json``) gives its connector itself, and one from the ``env`` of a Claude settings file.

Read through the system and never through ``ps``, so no value passes through another program. The caller
compares what it gets and keeps none of it: a bot's other keys are in here too.
"""

from __future__ import annotations

from itertools import dropwhile, takewhile
import os
from pathlib import Path
import sys


def read(process: int) -> dict[str, str] | None:
    """What the Claude in ``process`` has, by name, or None when that is not known: the process is gone or
    another user's, the system gives nothing, or it is not Claude, as before a pane's shell becomes it.

    That is told by the program's own name, as ``bridge_state`` does. The shell's command line has
    ``exec .../claude`` in it, so it says nothing. A shell becomes Claude once and never goes back, so on
    Linux, where the two are read apart, the name comes first.
    """
    try:
        names, variables = (_macos if sys.platform == "darwin" else _linux)(process)
    except OSError:
        return None
    had = dict(one.split("=", 1) for one in variables if "=" in one)
    # Every session has a PATH, so without one these are not its variables.
    return had if "claude" in map(os.path.basename, names) and "PATH" in had else None


def _linux(process: int) -> tuple[list[str], list[str]]:
    folder = Path(f"/proc/{process}")
    names = [os.fsdecode((folder / "comm").read_bytes().rstrip(b"\n")),
             os.fsdecode((folder / "cmdline").read_bytes().partition(b"\0")[0])]
    return names, os.fsdecode((folder / "environ").read_bytes()).split("\0")


def _macos(process: int) -> tuple[list[str], list[str]]:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    which, size, found = (ctypes.c_int * 3)(1, 49, process), ctypes.c_size_t(0), None  # KERN_PROCARGS2
    for _ in range(2):  # how much there is, and then that
        found = ctypes.create_string_buffer(size.value) if size.value else None
        if libc.sysctl(which, 3, found, ctypes.byref(size), None, ctypes.c_size_t(0)):
            raise OSError(ctypes.get_errno(), "the process cannot be read")
    return _taken_apart(found.raw[:size.value] if found else b"")


def _taken_apart(found: bytes) -> tuple[list[str], list[str]]:
    """macOS gives the number of arguments, the program's path, the arguments and the variables, and after an empty
    one some strings of its own. A program that gave itself a title leaves empty ones where its arguments were. The
    variables of a program of the system's own, such as ``/bin/zsh``, are left out."""
    program, _, rest = os.fsdecode(found[4:]).partition("\0")
    parts = rest.lstrip("\0").split("\0")
    after = dropwhile(lambda one: not one, parts[int.from_bytes(found[:4], sys.byteorder):])
    return [program, parts[0]], list(takewhile(bool, after))
