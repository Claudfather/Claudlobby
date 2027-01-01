"""Kernel membership predicates for the supervisor adapter: 0 external, 1 member, 3 unknown."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess


def claude_ancestor(pid: int, *, run) -> int | None:
    """The nearest Claude on this caller's parent chain. Never search other sessions."""
    def field(name):
        result = run(["ps", "-o", name + "=", "-p", str(pid)], limit=5)
        return result.stdout.strip() if not result.returncode else ""

    for _ in range(32):
        if pid <= 1:
            break
        name = field("comm")
        if not name:
            break
        if name.rsplit("/", 1)[-1] == "claude" or re.search(r"(?:^|/)claude(?: |$)", field("args")):
            return pid
        parent = field("ppid")
        if not parent.isdecimal() or int(parent) == pid:
            break
        pid = int(parent)
    return None


def ancestry(pid: int, *, run=None) -> list[int]:
    chain = []
    while pid > 1:
        if pid in chain or len(chain) >= 256:
            raise ValueError("invalid process ancestry")
        chain.append(pid)
        command = ["ps", "-p", str(pid), "-o", "ppid="]
        if run is None:
            result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=5)
        else:
            result = run(command, limit=5)
            result.check_returncode()
        parent = int(result.stdout.strip())
        if parent < 1:
            raise ValueError("incomplete process ancestry")
        pid = parent
    if not chain:
        raise ValueError("caller is not an ordinary process")
    return chain


def _control_groups(pid: int, groups: dict) -> list[str]:
    """PID's systemd control groups, read from /proc once per process: ``groups`` keeps each answer."""
    if pid not in groups:
        try:
            found = []
            for row in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
                hierarchy, controllers, path = row.split(":", 2)
                if hierarchy == "0" or "name=systemd" in controllers.split(","):
                    if not path.startswith("/"):
                        raise ValueError("invalid process control group")
                    found.append(path)
            if not found:
                raise ValueError("systemd control group unavailable")
            groups[pid] = found
        except (OSError, ValueError) as exc:
            groups[pid] = exc
    if isinstance(groups[pid], Exception):
        raise groups[pid]
    return groups[pid]


def _member(mode: str, target: str, chain: list[int], groups: dict) -> bool:
    """Whether TARGET hosts the process CHAIN; raises when that is unknown."""
    if mode == "launchd":
        selected, separator, jobs = target.partition(":")
        pids = {int(pid) for pid in jobs.split()}
        if not separator or not pids or any(pid <= 1 for pid in pids):
            raise ValueError("invalid loaded job pids")
        if selected != "-" and int(selected) in chain:
            return True
        if pids.intersection(chain):
            return False
        raise ValueError("no owning launchd job in caller ancestry")
    if mode not in {"cgroup", "unit"}:
        raise ValueError("unknown membership predicate")
    if mode == "cgroup":
        if not target.startswith("/") or target == "/" or "\n" in target:
            raise ValueError("invalid unit control group")
    elif not re.fullmatch(r"(?:[A-Za-z0-9_.@:-]|\\x[0-9A-Fa-f]{2})+\.service", target):
        raise ValueError("invalid exact unit name")
    result = False
    for pid in chain:
        paths = _control_groups(pid, groups)
        if mode == "cgroup":
            result |= any(path == target or path.startswith(target + "/") for path in paths)
        else:
            for path in paths:
                components = path.split("/")[1:]
                if target in components:
                    result = True
                elif any("\\x" in component and component.endswith(".service")
                         for component in components):
                    # A kernel-escaped service name might denote this
                    # unit; absence of a plain-text match is no proof.
                    raise ValueError("ambiguous escaped unit cgroup")
    return result


def each(caller: str, checks: list[str], *, run=None) -> list[int]:
    """Return the membership verdict for each (mode, target) pair in order.

    The ancestry is read before the first predicate and again after the last; if it
    changed, or cannot be read, every answer is 3. Each process's control groups are
    read once for all predicates.
    """
    def observe():
        pid = int(caller)
        return ancestry(pid) if run is None else ancestry(pid, run=run)

    pairs = list(zip(checks[::2], checks[1::2]))
    try:
        chain = observe()
    except subprocess.TimeoutExpired:
        if run is not None:
            raise
        return [3] * len(pairs)
    except (OSError, ValueError, subprocess.SubprocessError):
        return [3] * len(pairs)
    groups, results = {}, []
    for mode, target in pairs:
        try:
            results.append(int(_member(mode, target, chain, groups)))
        except (OSError, ValueError, subprocess.SubprocessError):
            results.append(3)
    try:
        if observe() != chain:
            raise ValueError("process ancestry changed during observation")
    except subprocess.TimeoutExpired:
        if run is not None:
            raise
        return [3] * len(pairs)
    except (OSError, ValueError, subprocess.SubprocessError):
        return [3] * len(pairs)
    return results


if __name__ == "__main__":  # claude-session-pid.sh also serves the bot health skills
    import sys

    def query(argv, *, limit):
        return subprocess.run(argv, capture_output=True, text=True, timeout=limit)

    try:
        owner = claude_ancestor(int(sys.argv[1]), run=query)
    except (ValueError, OSError, subprocess.SubprocessError):
        owner = None
    if owner is None:
        sys.exit(3)
    print(owner)
