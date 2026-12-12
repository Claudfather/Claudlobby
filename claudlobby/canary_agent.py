"""Offline provider fixture for the disposable two-bot runtime canary.

Model only the provider's side of launch, including its PID record. The normal
pending-launch adopter must independently verify the live process in tmux.
This program never writes Claudlobby's receipt or a readiness marker.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tty


def _start():
    if sys.platform == "darwin":
        started = subprocess.check_output(
            ["ps", "-p", str(os.getpid()), "-o", "lstart="],
            env={"LC_ALL": "C", "TZ": "UTC", "PATH": os.defpath}, text=True,
        ).strip()
        return started, "darwin"
    ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    machine = Path("/etc/machine-id").read_text().strip()
    return ticks, f"linux:{machine}:{os.readlink('/proc/self/ns/pid')}"


def main():
    if sys.argv[1:] == ["--version"]:
        print("2.1.330 (Claude Code fixture)")
        return
    base = Path(__file__).resolve().parent
    directory = Path.cwd()
    if (Path.home() != base / "home" or directory.name not in {"manager", "worker"}
            or directory.parent != base / "data/local/canary/runtime/bots"):
        raise SystemExit("outside canary")
    account = base / "home" / directory.name
    flag = "--resume" if "--resume" in sys.argv else "--session-id"
    sid = sys.argv[sys.argv.index(flag) + 1]
    from uuid import UUID
    if str(UUID(sid)) != sid:
        raise SystemExit("invalid fixture session")
    import re
    transcript = account / "projects" / re.sub("[^A-Za-z0-9]", "-", str(directory)) / (sid + ".jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    with transcript.open("a") as output:
        print(json.dumps({"sessionId": sid, "type": "canary"}), file=output)
    record = account / "sessions" / f"{os.getpid()}.json"
    record.parent.mkdir(exist_ok=True)
    start, domain = _start()
    record.write_text(json.dumps(dict(pid=os.getpid(), sessionId=sid, cwd=str(directory),
                                      procStart=start, pidDomain=domain, kind="interactive", entrypoint="cli")))
    tty.setraw(0)
    # Keep a real non-empty static pane for the pulse detector. No activity
    # clock or pulse state is manufactured by the fixture.
    if directory.name == "worker":
        print("Canary worker waiting", flush=True)
    else:
        print("> ", end="", flush=True)
    while chunk := os.read(0, 4096):
        os.write(1, chunk.replace(b"\r", b"\r\n> "))


if __name__ == "__main__":
    main()
