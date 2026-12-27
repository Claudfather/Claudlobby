"""How long the process of each bot's session has run and how much memory it holds (#3262), for `fleet status`.

One `ps` answers for every bot. On Linux a process counts as the swap alert counts it (`memory-thrash.py`): its own
share of what is in memory and of what is swapped out. A Mac has `ps`'s size of each process, and nothing says there
what is swapped out. What could not be read is None with its reason, never 0.
"""

from __future__ import annotations

import os
import platform
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .paths import load_lib_module

_PROC = Path("/proc")
_PS = ("/bin/ps", "-axo", "pid=,ppid=,etime=,rss=")
#: One line of its answer: process, parent, [[days-]hours:]minutes:seconds since the start, KiB in memory.
_ROW = re.compile(r"^ *(\d+) +(\d+) +(?:(\d+)-)?((?:\d+:)?\d+:\d+) +(\d+) *$", re.MULTILINE)

NOT_NAMED = "tmux names no single running process for its session"
NOT_LISTED = "the list of this computer's processes could not be read"
GONE = "its process is not in the list of this computer's processes"
NO_SIZE = "how much memory it holds could not be read"


@dataclass(frozen=True)
class SessionProcess:
    pid: int | None = None
    age_secs: int | None = None
    # Of the process and everything below it. swapped_kib is always None on a Mac.
    resident_kib: int | None = None
    swapped_kib: int | None = None
    reason: str | None = None  # why there is no age, or no size
    # The share of one core the process alone takes while no turn runs, as keepalive last read it, and when.
    idle_cpu_pct: float | None = None
    idle_cpu_at: str | None = None


def _processes() -> dict[int, tuple[int, int, int]] | None:
    """Every process here as pid: (parent, seconds since it started, KiB in memory), None when `ps` cannot say."""
    try:
        listed = subprocess.run(_PS, capture_output=True, check=True, timeout=10, env={"LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = {}
    for pid, parent, days, clock, size in _ROW.findall(listed.decode("ascii", "replace")):
        seconds = 0
        for part in clock.split(":"):
            seconds = seconds * 60 + int(part)
        rows[int(pid)] = (int(parent), int(days or 0) * 86400 + seconds, int(size))
    return rows if os.getpid() in rows else None  # a list without this process leaves others out too


def _with_all_below(root: int, below: dict[int, list[int]]) -> set[int]:
    found, new = {root}, [root]
    while new:
        new = [pid for parent in new for pid in below.get(parent, ()) if pid not in found]
        found.update(new)
    return found


def _sizes(root: int, tree: set[int], rows: dict, footprint) -> tuple[int | None, int | None]:
    """KiB in memory and swapped out, of the whole tree. A session's own process always holds some memory: where
    nothing says how much, the sum of the others is no answer."""
    if footprint is None:
        return (sum(rows[pid][2] for pid in tree), None) if rows[root][2] else (None, None)
    each = {pid: footprint(_PROC / str(pid)) for pid in tree}
    if not any(each[root]):
        return None, None
    return sum(resident for resident, _ in each.values()), sum(swapped for _, swapped in each.values())


def read(pids: dict[str, int | None], scripts: Path) -> dict[str, SessionProcess]:
    """The process of each bot's session. ``pids`` are the ones tmux names, None where it names no single one."""
    named = any(pids.values())
    rows = _processes() if named else None
    linux, footprint = platform.system() == "Linux", None
    if rows and linux:
        footprint = getattr(load_lib_module(scripts, "memory-thrash.py"), "_footprint", None)
    below: dict[int, list[int]] = {}
    for pid, (parent, _, _) in (rows or {}).items():
        below.setdefault(parent, []).append(pid)

    found = {}
    for bot, pid in pids.items():
        if pid is None:
            found[bot] = SessionProcess(reason=NOT_NAMED)
        elif rows is None:
            found[bot] = SessionProcess(pid, reason=NOT_LISTED)
        elif pid not in rows:
            found[bot] = SessionProcess(pid, reason=GONE)
        else:
            resident, swapped = (None, None) if linux and footprint is None else _sizes(
                pid, _with_all_below(pid, below), rows, footprint)
            found[bot] = SessionProcess(pid, rows[pid][1], resident, swapped, NO_SIZE if resident is None else None)
    return found
