"""Observe the exact pane process and any background work under it."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple


class SessionPane(NamedTuple):
    pid: int
    created: int
    idle: bool
    start: str | None = None


def sole_pane(run, tmux, label, session, tmpdir) -> tuple[int, int, str] | None:
    """Return the live PID, generation and pane ID only for a single-pane session."""
    result = run([tmux, "-L", label, "list-panes", "-s", "-t", f"={session}:",
                  "-F", "#{pane_dead}:#{pane_pid}:#{session_created}:#{pane_id}"], tmux_tmpdir=tmpdir)
    match = re.fullmatch(r"0:([1-9][0-9]*):([0-9]+):(%[0-9]+)\n?", result.stdout)
    if result.returncode or not match:
        return None
    return int(match[1]), int(match[2]), match[3]


def matches_pattern(frame: str, patterns: str | None) -> bool:
    """Keep the operator's POSIX extended expressions, including character classes."""
    return bool(patterns) and subprocess.run(
        ["grep", "-E", "-e", patterns], input=(frame + "\n").encode(), stdout=subprocess.DEVNULL
    ).returncode == 0


def _process_start(pid: int, run) -> str | None:
    """Keep the recorded kernel identity format across upgrades."""
    if sys.platform == "darwin":
        result = run(["ps", "-p", str(pid), "-o", "lstart="])
        if not result.returncode and result.stdout.strip():
            return "Darwin:" + result.stdout.strip()
    elif sys.platform == "linux":
        process = Path("/proc") / str(pid)

        def ticks():
            return (process / "stat").read_text().rsplit(")", 1)[1].split()[19]

        if process.stat().st_uid == os.getuid():
            start = ticks()
            machine = Path("/etc/machine-id").read_text().strip()
            namespace = os.readlink(process / "ns/pid")
            if (start.isdecimal() and re.fullmatch("[0-9a-f]{32}", machine)
                    and re.fullmatch(r"pid:\[[0-9]+\]", namespace) and ticks() == start):
                return f"Linux:{start}:linux:{machine}:{namespace}"
    return None


def _refused_and_ended(data: Path) -> bool:
    refused, tool = data / ".signed-out", data / ".last-tool-call"
    return (refused.is_file() and (data / ".turn-ended").is_file() and not (data / ".turn-open").exists()
            and (not tool.exists() or tool.stat().st_mtime_ns <= refused.stat().st_mtime_ns))


def observe_session(run, tmux, bot_dir: Path, label: str, tmpdir: str, *,
                    caller: int | None, process_start: bool) -> SessionPane | None:
    """Bind a single capture to the configured server and a stable pane generation."""
    from .pane_state import read_frame, session_idle
    from .supervisor_caller import claude_ancestor
    from .supervisor_socket import private_server

    if (not tmux or not bot_dir.is_absolute() or not Path(tmpdir).is_absolute()
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", label)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", bot_dir.name)):
        return None

    def identity():
        return sole_pane(run, tmux, label, bot_dir.name, tmpdir)

    def capture(*flags):
        result = run([tmux, "-L", label, "capture-pane", "-t", pane_id, "-p", *flags, "-S", "-80"],
                     tmux_tmpdir=tmpdir)
        return result.stdout.encode() if not result.returncode else None

    try:
        if private_server(bot_dir) != (label, tmpdir):
            return None
        pane = identity()
        if not pane or pane[0] <= 1:
            return None
        pid, created, pane_id = pane
        if caller is not None and claude_ancestor(int(caller), run=run) != pid:
            return None
        frame = read_frame(capture)
        if frame is None:
            return None
        idle = not matches_pattern(frame, os.environ.get("KEEPALIVE_BUSY_PATTERNS")) and session_idle(
            frame, refused_and_ended=_refused_and_ended(bot_dir / "data"),
            extra_idle=matches_pattern(frame, os.environ.get("KEEPALIVE_IDLE_PATTERNS")))
        start = _process_start(pid, run) if process_start else None
        if (process_start and not start) or identity() != pane:
            return None
        return SessionPane(pid, created, idle, start)
    except (OSError, ValueError, IndexError):
        return None


def background_command(pid: str) -> str | None:
    """None for no known command, empty for running without one safe program name."""
    if not re.fullmatch("[1-9][0-9]*", pid):
        return None

    def processes(*args):
        return subprocess.check_output(["ps", *args], stderr=subprocess.DEVNULL,
                                       timeout=3, errors="replace").splitlines()

    parents, shells = {}, set()
    for line in processes("-axwwo", "pid=,ppid=,args="):
        fields = line.split(None, 2)
        if len(fields) >= 2:
            parents[fields[0]] = fields[1]
            if len(fields) == 3 and "/shell-snapshots/" in fields[2]:
                shells.add(fields[0])

    def below(child):
        seen = set()
        while child in parents and child not in seen and child != "1":
            if child == pid:
                return True
            seen.add(child)
            child = parents[child]
        return False

    running = {shell for shell in shells if below(shell)}
    if not running:
        return None
    names = set()
    for line in processes("-axo", "pid=,comm="):
        fields = line.split(None, 1)
        if len(fields) != 2 or fields[0] in shells or parents.get(fields[0]) not in running:
            continue
        # A process title can hold arguments. An absolute path containing
        # spaces cannot be distinguished from a path followed by arguments.
        title = fields[1].rstrip()
        if title.startswith("/") and " " in title:
            continue
        name = title.partition(" ")[0].rsplit("/", 1)[-1]
        if re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", name):
            names.add(name)
    return names.pop() if len(names) == 1 else ""


if __name__ == "__main__":  # fleet-pulse.sh until the sweep moves into core
    try:
        command = background_command(sys.argv[1])
    except (OSError, subprocess.SubprocessError):
        sys.exit(2)
    if command is None:
        sys.exit(1)
    sys.stdout.write(command)
