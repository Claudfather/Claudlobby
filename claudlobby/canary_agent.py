"""Offline provider fixture for the disposable two-bot runtime canary.

Model only the provider's side of launch, including its PID record. The normal
pending-launch adopter must independently verify the live process in tmux.
This program never writes Claudlobby's receipt or a readiness marker.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import termios
import time
import tty
from typing import NamedTuple


FAULT_EXIT_SECONDS = 15
SLOW_MANAGER_SECONDS = 3
HOOK_SHELL = ("/bin/bash", "-c")
AGED_READ_CASES = ("held", "stalled")
HOST_PLACEHOLDER = "offline_canary_placeholder"
TIER_LABELS = {"HOST": "host", "ROOT": "root", "FLEET": "fleet", "BOT": "bot",
               "CONTEST": "bot", "GUARDED": "host", "BLANK": ""}
DRAFT_TEXT = "Canary unsent draft"
HELD_PROMPT = "❯\u00a0" + DRAFT_TEXT
REDRAW = "\x1b[2J\x1b[H"
EMPTY_PROMPT = REDRAW + "> "
_APPEND = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK


class OfflineControl(NamedTuple):
    name: str
    token: bytes


WORKER_EXIT = OfflineControl("worker-exit", b"x")
WORKER_IDLE = OfflineControl("worker-idle", b"i")
# Preserve request order even when the agent is busy running a hook.
MANAGER_PIPE = "manager-control"
MANAGER_CONTROLS = {
    "hold-draft": OfflineControl(MANAGER_PIPE, b"h"),
    "discard-draft": OfflineControl(MANAGER_PIPE, b"d"),
    "ignore-input": OfflineControl(MANAGER_PIPE, b"i"),
    "hide-prompt": OfflineControl(MANAGER_PIPE, b"b"),
    "accept-input": OfflineControl(MANAGER_PIPE, b"a"),
}


def agent_pipes(bot, worker_activity, unit_alerts):
    if bot == "worker":
        return (WORKER_EXIT.name, WORKER_IDLE.name) if worker_activity in AGED_READ_CASES else (WORKER_EXIT.name,)
    return (MANAGER_PIPE,) if bot == "manager" and unit_alerts else ()


_MANAGER_STEPS = {
    (None, MANAGER_CONTROLS["hold-draft"]): ("draft", "draft held"),
    ("draft", MANAGER_CONTROLS["discard-draft"]): (None, "draft discarded"),
    (None, MANAGER_CONTROLS["ignore-input"]): ("ignoring", "ignoring input"),
    (None, MANAGER_CONTROLS["hide-prompt"]): ("blank", "prompt hidden"),
    ("blank", MANAGER_CONTROLS["accept-input"]): (None, "prompt drawn"),
    ("ignoring", MANAGER_CONTROLS["accept-input"]): (None, "accepting input"),
}


def _manager_control(control, pending, mode, stdin_ready, receipts):
    """Switch only at an idle prompt, or discard our own untouched draft."""
    step = _MANAGER_STEPS.get((mode, control))
    if stdin_ready or step is None or (pending and mode != "draft"):
        print("manager control refused", file=receipts)
        return mode
    next_mode, receipt = step
    if next_mode == "draft":
        pending.extend(DRAFT_TEXT.encode())
        print(REDRAW + HELD_PROMPT, end="", flush=True)
    elif next_mode == "blank":
        print(REDRAW, end="", flush=True)
    elif mode in ("draft", "blank"):
        pending.clear()
        print(EMPTY_PROMPT, end="", flush=True)
    print(receipt, file=receipts)
    return next_mode


def open_fault(path):
    return os.open(path, _APPEND)


@contextmanager
def locked_fault(path, fd=None):
    """Take ownership of the open fd and serialize an exit with disarm."""
    if fd is None:
        fd = open_fault(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        info = os.fstat(fd)
        # The controller may have cleared this fault after open, or even
        # armed another one. Never count an exit on the old inode.
        if not os.path.samestat(info, path.lstat()):
            raise FileNotFoundError("fault superseded")
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_size > 4096):
            raise ValueError("invalid recurring fault record")
        yield fd, info.st_size
    finally:
        os.close(fd)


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


def hook_commands(settings, event, tool=""):
    """Replay the composed command groups in provider order, matching whole tool names."""
    for group in settings["hooks"][event]:
        matcher = group.get("matcher")
        if matcher and matcher != "*" and not re.fullmatch(matcher, tool):
            continue
        for hook in group["hooks"]:
            if hook["type"] != "command":
                raise ValueError("unsupported provider hook type")
            yield hook["command"]


def _hooks(directory, sid, event, **fields):
    settings = json.loads((directory / ".claude/settings.local.json").read_text())
    payload = json.dumps(dict(hook_event_name=event, session_id=sid, cwd=str(directory), **fields)).encode()
    for command in hook_commands(settings, event, fields.get("tool_name", "")):
        # Inherited stderr draws over the empty prompt. A Plane warning can
        # then look like an unsent draft to a real native checkpoint.
        result = subprocess.run([*HOOK_SHELL, command], input=payload, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=15)
        if result.returncode or result.stderr:
            with _canary_log(directory, "canary-hooks.log") as log:
                print(f"{event} exit={result.returncode} stderr={bool(result.stderr)}", file=log)


def _canary_log(directory, name):
    # Never retain raw hook output, prompts, arguments or unsubmitted text.
    path = directory / "logs" / name
    fd = os.open(path, _APPEND | os.O_CREAT, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("invalid canary log")
    return os.fdopen(fd, "a", buffering=1)


def _receipt(prompt):
    # Match only the rendered fixture text, with or without the shell guard.
    if prompt.removeprefix("set +H; ") == "Canary startup for manager":
        return "authored startup"
    if prompt in {"/reload-plugins", "/reload-skills"}:
        return prompt
    fault = re.match(r"\[FLEET-PULSE\] (worker|absent) (session_missing|unit_missing|service_down)(?= )", prompt)
    if fault:
        return fault.group()
    if (prompt.startswith("[FLEET-PULSE] worker stopped — on purpose since ")
            and "A reminder, not an outage" in prompt):
        return "worker stop reminder"
    alert = re.search(r"\[FLEET-PULSE\] (manager|worker) (input_held|activity_stuck)\b", prompt)
    if alert:
        # The menu warning also mentions Enter. Preserve the actual remedy.
        remedies = ("operator presses Enter in its pane", "do not restart")
        return " ".join([alert.group(), *(text for text in remedies if text in prompt)])
    return "other"


def _tier_labels():
    # Only the fixed synthetic labels can reach the public bot log.
    labels = {}
    for key in TIER_LABELS:
        value = os.environ.get("CANARY_TIER_" + key)
        labels[key] = value if value in TIER_LABELS.values() else None
    labels["host_placeholder"] = os.environ.get("GITHUB_PAT") == HOST_PLACEHOLDER
    return labels


def main():
    if sys.argv[1:] == ["--version"]:
        print("2.1.330 (Claude Code fixture)")
        return
    base = Path(__file__).resolve().parent
    directory = Path.cwd()
    if (Path.home() != base / "home" or directory.name not in {"manager", "worker"}
            or directory.parent != base / "data/local/canary/runtime/bots"):
        raise SystemExit("outside canary")
    if directory.name == "worker" and os.environ.get("CANARY_RECORD_TIERS") == "1":
        with _canary_log(directory, "canary-tiers.log") as log:
            print(json.dumps(_tier_labels()), file=log)
    account = base / "home" / directory.name
    flag = "--resume" if "--resume" in sys.argv else "--session-id"
    sid = sys.argv[sys.argv.index(flag) + 1]
    from uuid import UUID
    if str(UUID(sid)) != sid:
        raise SystemExit("invalid fixture session")
    transcript = account / "projects" / re.sub("[^A-Za-z0-9]", "-", str(directory)) / (sid + ".jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    record = account / "sessions" / f"{os.getpid()}.json"
    record.parent.mkdir(exist_ok=True)
    start, domain = _start()
    # Only the offline agents listen to their respective fixture FIFOs.
    # The controller has no PID or signal authority.
    controls = {}
    crash_at = None
    activity = os.environ.get("CANARY_WORKER_ACTIVITY")
    manager = directory.name == "manager"
    dialog = manager and os.environ.get("CANARY_MANAGER_DIALOG") == "1"
    unit_alerts = manager and os.environ.get("CANARY_RECORD_UNIT_ALERTS") == "1"
    slow = manager and os.environ.get("CANARY_SLOW_MANAGER") == "1"
    receipts = _canary_log(directory, "canary-input.log") if any((activity, dialog, unit_alerts, slow)) else None
    if receipts:
        if dialog and (flag == "--resume") != transcript.is_file():
            raise SystemExit("manager launch mode disagrees with its fixture transcript")
        print("listening", file=receipts)
        # Report just the session number, never the socket or process ID.
        if unit_alerts:
            tmux = re.fullmatch(r".+,[0-9]+,([0-9]+)", os.environ.get("TMUX", ""))
            if tmux:
                print(f"tmux session {tmux[1]}", file=receipts)
        if dialog and flag == "--resume":
            print("resumed", file=receipts)
    with transcript.open("a") as output:
        print(json.dumps({"sessionId": sid, "type": "canary"}), file=output)
    aged_read = activity in AGED_READ_CASES
    fresh = flag != "--resume"
    # A new Read on dialog resume would mask an old UNKNOWN observation.
    if (dialog and fresh) or aged_read or (directory.name == "worker" and activity == "tool"):
        # Only the composed hook records activity. In the aged Read cases
        # both bots start with a Read, then the manager returns to idle.
        _hooks(directory, sid, "PreToolUse", tool_name="Read",
               tool_input={"file_path": str(directory / "CLAUDE.md")})
    if directory.name == "worker":
        # Pin the fault present at launch before accepting new requests.
        # Hold no lock during the delay, so clear can disarm immediately.
        try:
            generation = open_fault(base / "repeat-exit")
        except FileNotFoundError:
            pass
        else:
            crash_at = time.monotonic() + FAULT_EXIT_SECONDS
    for pipe in agent_pipes(directory.name, activity, unit_alerts):
        flags = os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
        controls[os.open(base / pipe, flags)] = pipe
    inputs = [0, *controls]
    record.write_text(json.dumps(dict(pid=os.getpid(), sessionId=sid, cwd=str(directory),
                                      procStart=start, pidDomain=domain, kind="interactive", entrypoint="cli")))
    if slow:
        # As in the late input-box rehearsal, entering raw mode discards
        # anything typed too early (#2136).
        time.sleep(SLOW_MANAGER_SECONDS)
    tty.setraw(0)
    prompt_bytes = b"> "
    if manager and aged_read:
        # Save the insertion point, draw three footer lines, then return to it.
        prompt_bytes = b"\x1b[J--------\r\n> \x1b7\r\n--------\r\n\r\n  auto mode on\x1b8"
    # Keep a real non-empty static pane for the pulse detector. No activity
    # clock or pulse state is manufactured by the fixture.
    if directory.name == "worker" and activity == "limited" and fresh:
        # A limit without a reset time cannot trigger a timed resume.
        line = "You've hit your session limit"
        _hooks(directory, sid, "StopFailure", error="rate_limit", last_assistant_message=line)
        print(line, flush=True)
        print("limit shown", file=receipts)
    elif manager or activity in ("tool", "limited"):
        # A resumed limited worker returns to an empty prompt.
        os.write(1, prompt_bytes)
        if slow:
            print("delayed prompt drawn", file=receipts)
    else:
        if activity == "held":
            print(HELD_PROMPT, end="", flush=True)
        elif activity in ("turn", "stalled"):
            print("Working (esc to interrupt)", flush=True)
        else:
            print("Canary worker waiting", flush=True)
    pending = bytearray()
    manager_mode = None
    while True:
        remaining = None if crash_at is None else max(0, crash_at - time.monotonic())
        ready, _, _ = select.select(inputs, [], [], remaining)
        if crash_at is not None and time.monotonic() >= crash_at:
            try:
                with locked_fault(base / "repeat-exit", generation) as (fd, _):
                    os.write(fd, b"x")
                    os._exit(42)  # release the lock only as the worker exits
            except FileNotFoundError:
                crash_at = None
        for fd, pipe in controls.items():
            if fd not in ready:
                continue
            try:
                control = OfflineControl(pipe, os.read(fd, 1))
            except BlockingIOError:
                continue
            if control == WORKER_EXIT:
                os._exit(42)
            if control in MANAGER_CONTROLS.values():
                manager_mode = _manager_control(control, pending, manager_mode, 0 in ready, receipts)
                continue
            if control != WORKER_IDLE:
                continue
            # A stalled startup may already have bytes without Enter. A
            # fresh prompt must not prepend them to the next submission.
            pending.clear()
            termios.tcflush(0, termios.TCIFLUSH)
            ready.clear()  # the old readable-stdin notification is stale
            print(EMPTY_PROMPT, end="", flush=True)
            print("prompt reset", file=receipts)
        if 0 not in ready:
            continue
        chunk = os.read(0, 4096)
        if not chunk:
            return
        if manager_mode in ("ignoring", "blank"):
            # Leave the display unchanged. Never echo or buffer dropped bytes.
            print("ignored Enter" if b"\r" in chunk else "ignored input", file=receipts)
            continue
        manager_mode = None  # even typed text identical to the fixture's is private
        if receipts:
            print("input", file=receipts)
        os.write(1, chunk.replace(b"\r", b"\r\n" + prompt_bytes))
        pending.extend(chunk)
        # tmux submits with CR. Literal LFs are part of the message. Consume
        # every submission separately, including the initial startup prompt.
        while b"\r" in pending:
            raw, _, pending = pending.partition(b"\r")
            prompt = raw.decode("utf-8", errors="replace")
            if receipts:
                print(_receipt(prompt), file=receipts)
            _hooks(directory, sid, "UserPromptSubmit", prompt=prompt)
            if dialog and prompt == "/reload-skills":
                # Replace the prompt with neither a running turn nor an input box.
                print(REDRAW + "error: pathspec did not match any file", flush=True)
                print("dialog shown", file=receipts)


if __name__ == "__main__":
    main()
