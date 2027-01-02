"""One bounded tracked submission through the selected native tmux owner.

The caller freezes destination identity/scope and records intent before calling.
This adapter validates literal native targets, not roster membership or runtime
health. It never records Plane facts, proves receipt, or retries a payload.
``submitted`` means the native payload/Enter call returned successfully; receiver
receipt plus wire-integrity evidence belong to the messaging operation owner.
Any started send failure is unknown unless the native owner explicitly reports
that its session precheck or occupied-input check dropped the send before any
pane write.

``press_held_enter`` is the second native call, made only by the operation owner
after a receipt wait found no receipt (#2105): it reads the pane, and presses one
Enter only when ``pane_state.held_delivery`` finds this message there: its text, or one
paste chip in a box that read_box found empty just before the send.

``send`` waits for two things before its native call, at most ``_COMPACTION_WAIT_S``
(60 s) for both: a start that still has its own first input to type
(``_await_start``), and a compaction in flight (#1053, build PR 6). While the host's
compaction slot holds a lease naming the destination's bot, ``send`` waits for it to
end, and ``press_held_enter`` presses nothing. The pane alone cannot tell: on Claude
Code 2.1.319 a compacting pane's footer draws "esc to interrupt" while its box
is empty or shows queued messages, but not while a message sits typed in the
box, and its "Compacting conversation…" line is not the activity line's shape.
A compaction that outlives the wait refuses a send its caller can run again
(``repeatable``, #3041): text typed there can stay in the box, unsubmitted, long after
the compaction, and until it is gone every other message is refused. A send that comes
once only goes in then, as to any busy bot, since a refusal would lose it.
The CLI, the locked repair and the shell callers share the slot reader in
``standalone/compaction_lease.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Literal

from .known_values import KNOWN_AGENT_CLIS
from .phase_timing import phase
from .plane.ids import ID_PATTERNS
from .standalone.resources import PackageResources
from .standalone import codex_pane, pane_state
from .turn_marks import still_starting


@dataclass(frozen=True)
class TransportDestination:
    """Frozen context-owner output; no environment or bot-directory discovery.

    tmux_tmpdir names the server namespace fixed by composition, independently
    of the invoking shell's TMPDIR/TMUX_TMPDIR. Paths are canonicalized once.
    """

    root: Path
    fleet: str
    socket: str
    session: str
    tmux_tmpdir: Path
    agent_cli: str = "claude"

    def __post_init__(self):
        if not isinstance(self.agent_cli, str) or self.agent_cli not in KNOWN_AGENT_CLIS:
            raise ValueError("unknown recipient CLI")
        for field in ("root", "tmux_tmpdir"):
            value = getattr(self, field)
            if not isinstance(value, Path) or not value.is_absolute() or not value.is_dir():
                raise ValueError(f"transport {field} requires an existing absolute directory")
            object.__setattr__(self, field, value.resolve())
        for field, pattern in (("fleet", r"[A-Za-z0-9_-]+"),
                               ("socket", r"[A-Za-z0-9][A-Za-z0-9_.-]*"),
                               ("session", r"[A-Za-z0-9_-]+")):
            value = getattr(self, field)
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"transport {field} must be a literal configured name")


_STANDALONE = Path(__file__).with_name("standalone")
_PANE_SEND = _STANDALONE / "pane_send.py"

# The transport's reason when the recipient's session is not there at all. A planned
# restart holds exactly this failure (planned_restart), so it is named once, here.
SESSION_ABSENT = "native session precheck dropped the send"
# Its reason when a compaction outlived the wait of a send that can be repeated (#3041).
COMPACTING = "recipient was still compacting after the wait; nothing was sent"
# Its reason when the recipient's input box held text, and how long a send tries again for it. Another sender's text
# can stand there for a moment after its Enter.
BOX_HELD = "recipient input already held text; nothing was sent"
_BOX_HELD_WAIT_S = 5
_MENU_OPEN = "recipient pane showed a menu; nothing was sent"
_COPY_MODE = "recipient pane was in tmux copy mode with a client attached; nothing was sent"
_MODE_NOT_LEFT = "recipient pane stayed in a tmux mode after a cancel; nothing was sent"


@dataclass(frozen=True)
class TransportOutcome:
    status: Literal["submitted", "failed", "unknown"]
    wire_sha256: str | None = None
    wire_bytes: int | None = None
    native_returncode: int | None = None
    reason: str | None = None


class _StartedFailure(RuntimeError):
    """The process existed; a failed observation is not a no-effect proof."""


def _run(command, *, input, env, timeout):
    """Bound the worker and all its native children, including cleanup waits."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env, start_new_session=True)
    try:
        stdout, stderr = process.communicate(input=input, timeout=timeout)
    except BaseException as exc:
        # No process-table scan: only this invocation's new process group.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            # Give EXIT traps a bounded chance to remove credential files, then
            # enforce the deadline even if a child ignores TERM or holds a pipe.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                stdout, stderr = getattr(exc, "output", None), getattr(exc, "stderr", None)
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        if isinstance(exc, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from None
        if isinstance(exc, OSError):
            raise _StartedFailure("native process observation failed") from exc
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _proof(output: bytes | None) -> tuple[int | None, str | None, int | None]:
    match = re.fullmatch(rb"transport-v1\tinvoked\ntransport-v1\tresult\t([0-9]+)\t"
                         rb"(sha256:[0-9a-f]{64})?\t([0-9]+)?\n", output or b"")
    if not match:
        return None, None, None
    rc, digest, length = match.groups()
    if (digest is None) != (length is None):
        return None, None, None
    return int(rc), digest.decode() if digest else None, int(length) if length else None


# A delivery waits this long at most for the destination's compaction to end,
# reading the slot every _COMPACTION_POLL_S. The build plan's bound: a CLI call
# held longer, with its native call and receipt wait after it, would outlive the
# 2-minute default limit of the tool call a manager runs it in.
_COMPACTION_WAIT_S = 60
_COMPACTION_POLL_S = 2
_sleep = time.sleep
_clock = time.monotonic


def compaction_lease(package: PackageResources, destination: TransportDestination, *,
                     timeout: float = 5, runner=None) -> float | None:
    """Seconds left on a live compaction lease naming the destination's bot, or
    None: no lease names it, the release has no slot, or the slot could not be
    read (#1053, build PR 6), which one stderr line names. One read of the
    slot under the destination's data root; nothing is sent. A release without
    the slot starts no process."""
    if not isinstance(destination, TransportDestination):
        raise ValueError("a frozen TransportDestination is required")
    slot = package.native / "compaction-slot.py"
    if not slot.is_absolute() or not slot.is_file():
        return None
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root)}
    reader = _STANDALONE / "compaction_lease.py"
    command = [sys.executable or "python3", "-I", "-S", str(reader), str(slot),
               destination.fleet, destination.session]
    try:
        result = (runner or _run)(command, input=b"", env=env, timeout=timeout)
        answer = (result.stdout or b"").decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, OSError, _StartedFailure):
        answer = "no answer"
    found = re.fullmatch(r"held ([0-9]+(?:\.[0-9]+)?)\n", answer)
    if found:
        return float(found.group(1))
    if answer != "free\n":
        print(f"message transport: the compaction slot could not be read for "
              f"{destination.fleet}/{destination.session} ({answer.strip()[:200] or 'no answer'}); "
              "read as no compaction in flight", file=sys.stderr)
    return None


def _await_compaction(package: PackageResources, destination: TransportDestination,
                      read, repeatable: bool) -> bool:
    """Wait while a compaction lease names the destination's bot, at most
    _COMPACTION_WAIT_S (#1053, build PR 6). True when one still does at the limit and the
    send is ``repeatable``: then it must not go in (#3041). Any other send goes on past
    the limit as to any busy bot, and so does every send once the slot cannot be read."""
    start = _clock()
    left = read(package, destination)
    if left is None:
        return False
    while left is not None:
        elapsed = _clock() - start
        if elapsed >= _COMPACTION_WAIT_S:
            break
        _sleep(max(0.2, min(_COMPACTION_POLL_S, left, _COMPACTION_WAIT_S - elapsed)))
        left = read(package, destination)
    refused = left is not None and repeatable
    state = ("its compaction has ended" if left is None else "its compaction is still in flight, so "
             + ("nothing was sent" if refused else "the message goes in now, as to a busy bot"))
    print(f"message transport: waited {_clock() - start:.0f} s for {destination.fleet}/{destination.session}; "
          f"{state}", file=sys.stderr)
    return refused


def _await_start(destination: TransportDestination, began: float) -> bool:
    """Wait while a start still has its own first input to type, the resume command and
    the startup prompt, until _COMPACTION_WAIT_S after ``began``. False: it still has."""
    def starting() -> bool:
        return still_starting(destination.root, destination.socket, destination.session)

    if not starting():
        return True
    start = _clock()
    while (pending := starting()) and _clock() - began < _COMPACTION_WAIT_S:
        _sleep(0.5)
    print(f"message transport: waited {_clock() - start:.0f} s for {destination.fleet}/{destination.session}; "
          f"{'it is still starting, so nothing was sent' if pending else 'its start is over'}", file=sys.stderr)
    return not pending


# Why an idle-only send typed nothing, keyed by read_box's answer. The sender's
# own look before the send (message_operations._idle_only) and the native
# helper's look under the send lock (send's idle_only) give the same reasons.
# For "unknown" the helper refuses every other send too.
NOT_IDLE = {"busy": "recipient pane was busy; nothing was sent",
            "unknown": "recipient pane could not be read; nothing was sent",
            "taken": "another sender was typing into the recipient's pane; nothing was sent"}
# How long an idle-only send waits for that other sender. The helper's own wait is longer than
# send's timeout, and a send that is cut off counts as unknown although it typed nothing.
_IDLE_LOCK_WAIT_S = 5

# The native helper's refusals before it types: its stderr line at rc 4, and the
# failed attempt's reason. The helper computes the wire proof before admission,
# so those prepared bytes never crossed the pane and are not sent proof.
_REFUSALS = {
    b"pane_send: recipient-input-held; no payload or Enter was sent\n": BOX_HELD,
    b"pane_send: recipient-stopping; no payload or Enter was sent\n":
        "a stop is on record for the recipient (see its bot status); nothing was sent",
    b"pane_send: recipient-menu-open; no payload or Enter was sent\n": _MENU_OPEN,
    b"pane_send: recipient-first-use; no payload or Enter was sent\n":
        "recipient waits at one of Claude's first-use screens (see its bot status); nothing was sent",
    b"pane_send: recipient-copy-mode; no payload or Enter was sent\n": _COPY_MODE,
    b"pane_send: recipient-mode-not-left; no payload or Enter was sent\n": _MODE_NOT_LEFT,
    b"pane_send: recipient-busy; no payload or Enter was sent\n": NOT_IDLE["busy"],
    b"pane_send: recipient-unreadable; no payload or Enter was sent\n": NOT_IDLE["unknown"],
}

# The refusals that pass by themselves: once the recipient's input box is empty, the same message goes in
# (application_waiting.keep_refused). A stop, a missing session and a first-use screen need somebody to act.
PASSING = frozenset({COMPACTING, BOX_HELD, _MENU_OPEN, _COPY_MODE, _MODE_NOT_LEFT, NOT_IDLE["unknown"]})

# The native helper's rc 3 after it typed the payload and kept the Enter back:
# its stderr line, and what the unknown outcome names. Either the end of the
# payload was never seen in the box (#1236; the key leaves out the start of that
# line, which holds the session's name), or the pane was, or could not be shown
# not to be, in a tmux mode (#3301). The text may still be in the recipient's
# box, unsubmitted, so the outcome stays unknown.
_UNSUBMITTED = {
    b" never showed the typed payload, so the Enter was withheld and nothing was submitted; ":
        "the end of the text was never seen in the recipient's input box, so Enter was not pressed; "
        "the text may sit there unsent",
    b"pane_send: recipient-copy-mode; payload typed, Enter not pressed\n":
        "recipient pane entered tmux copy mode with a client attached after the payload was typed; "
        "Enter not pressed",
    b"pane_send: recipient-mode-not-left; payload typed, Enter not pressed\n":
        "recipient pane stayed in a tmux mode after a cancel, after the payload was typed; "
        "Enter not pressed",
    b"pane_send: recipient-unreadable; payload typed, Enter not pressed\n":
        "recipient pane could not be read after the payload was typed; Enter not pressed",
}

# The helper's line after an rc 0 when the pane could not be read after the Enter.
# The text was seen in the box before it, so the Enter most likely took it, but
# nobody saw that: no "submitted".
_NOT_SEEN = b" could not be read after the Enter, so whether it took the text is not known\n"


def typed_unconfirmed(status: str, native_returncode: int | None) -> bool:
    """Did this ``unknown`` send type its text? With rc 3 it withheld its Enter (#1236); with rc 0 it pressed Enter,
    and nobody could read the pane after it. The text can be in, or go in yet, so its owner waits for the receipt and
    looks at the box again (#2105), as after a ``submitted`` one."""
    return status == "unknown" and native_returncode in (0, 3)


def send(package: PackageResources, destination: TransportDestination, *, message_id: str | None,
         body: str, timeout: float = 30, runner=None, lease=None,
         idle_only: bool = False, repeatable: bool = False, wait_for_turn: bool = False) -> TransportOutcome:
    """Attempt exactly one native submission; no automatic payload/Enter retry.

    ``message_id`` names a message the caller has recorded: the text ends in its
    receipt line. None is for a text with no record, which is typed without one.
    The runner seam has subprocess byte-input semantics. Only pre-call validation
    inability to launch, native no-session preflight, and a refusal of the native
    helper before it writes (occupied input, a menu, a pane it cannot read) are
    definite failures.
    ``repeatable`` says that the caller can run this same request again: a compaction that
    outlives the wait below is then a definite failure too (``COMPACTING``), with nothing
    typed. Without it the text goes in, because nobody would send it a second time.
    With ``idle_only`` the native helper also refuses, typing nothing, when the
    capture it takes under the recipient's send lock, its last look before the
    first keystroke, shows a running turn.
    A timeout, partial send, malformed response, or interrupted native call is unknown.
    Wire proof describes prepared native bytes, not delivery, and may be absent
    even after submission.
    The isolated worker reads stdin and never retries a payload or Enter.
    Readiness and receipt-gated Enter repair belong to the operation owner.
    Before the native call it waits while a compaction lease names the
    destination's bot (_await_compaction, at most 60 s; ``lease`` stands in for
    compaction_lease), then while a start still has its own first input to type
    (_await_start, within the same 60 s). A start that takes longer fails the send as
    a missing session does. A box that holds text refuses the native call with nothing typed, so
    that one is made again, once a second for _BOX_HELD_WAIT_S: the send lock is free in between.
    ``timeout`` bounds the native call alone, not those waits.
    """
    if not isinstance(destination, TransportDestination):
        raise ValueError("a frozen TransportDestination is required")
    if message_id is not None and (not isinstance(message_id, str)
                                   or not re.fullmatch(ID_PATTERNS["msg"], message_id)):
        raise ValueError("canonical message ID required")
    if not isinstance(body, str) or not body or "\0" in body:
        raise ValueError("transport body must be nonempty text without null bytes")
    payload = body.encode("utf-8")
    if isinstance(timeout, bool) or not 0 < timeout <= 120:
        raise ValueError("transport timeout must be finite and in (0, 120]")
    began = _clock()
    if not package.native.is_absolute() or not package.native.is_dir() or not _PANE_SEND.is_file():
        return TransportOutcome("failed", reason="selected native helper unavailable")
    # No inherited shell startup/functions, tool overrides, trace/output paths,
    # recording controls or transport IDs. The adapter owns these exact controls.
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_MSG_ID": message_id or "",
           "PLANE_EMIT_DISABLED": "1"}
    if destination.agent_cli != "claude":
        if not message_id:
            return TransportOutcome("failed", reason="tracked terminal and message ID required")
        idle_only = True
    if idle_only:
        env.update(PANE_SEND_IDLE_ONLY="1", PANE_SEND_LOCK_WAIT_S=str(_IDLE_LOCK_WAIT_S))
    if message_id is not None:
        # One held while an update restarted the bot was accepted before any stop now
        # waiting (message_operations._held_for_restart), and gets this single try (planned_restart.deliver_held).
        from .planned_restart import held_message_ids
        if message_id in held_message_ids(destination.root):
            env["PANE_SEND_ACCEPTED"] = "1"
    if _await_compaction(package, destination, lease or compaction_lease, repeatable):
        return TransportOutcome("failed", reason=COMPACTING)
    if not _await_start(destination, began):
        return TransportOutcome("failed", reason=SESSION_ABSENT)
    if wait_for_turn and destination.agent_cli == "codex":
        # Observe without taking the pane lock. The sender still checks the
        # frozen recipient under lock before typing and never retries a write.
        deadline = began + _COMPACTION_WAIT_S
        while (left := deadline - _clock()) > 0:
            box = read_box(package, destination, busy=True, runner=runner, timeout=min(5, left))
            if box == "unknown":
                return TransportOutcome("failed", reason=NOT_IDLE["unknown"])
            if box != "busy":
                break
            _sleep(max(0, min(deadline - _clock(), _COMPACTION_POLL_S)))
        else:
            return TransportOutcome("failed", reason=NOT_IDLE["busy"])
    first = _clock()
    while True:
        outcome = _submit(destination, payload, env, timeout=timeout, runner=runner, idle_only=idle_only)
        if outcome.reason != BOX_HELD or _clock() - first >= _BOX_HELD_WAIT_S:
            return outcome
        _sleep(1)


def _submit(destination, payload, env, *, timeout, runner, idle_only=False) -> TransportOutcome:
    """One submission. A recording outage has its own deadline and never waits on startup."""
    command = [sys.executable, "-I", "-S", "-X", "utf8", str(_PANE_SEND),
               destination.agent_cli, destination.socket, destination.session]
    try:
        with phase("pane submit"):
            result = (runner or _run)(command, input=payload, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _, digest, length = _proof(exc.output)
        return TransportOutcome("unknown", digest, length, reason="native submission timed out")
    except OSError:
        return TransportOutcome("failed", reason="native process could not be launched")
    except _StartedFailure:
        return TransportOutcome("unknown", reason="native process observation failed")
    rc, digest, length = _proof(result.stdout)
    stderr = result.stderr or b""
    if rc == result.returncode == 0:
        if _NOT_SEEN in stderr:
            return TransportOutcome("unknown", digest, length, 0,
                                    "recipient pane could not be read after Enter was pressed; "
                                    "whether it took the text is not known")
        return TransportOutcome("submitted", digest, length, 0)
    if (rc == result.returncode == 1 and digest is None and length is None
            and b"bot_tmux_send: session '" in stderr
            and b" not found on socket '" in stderr
            and b"send dropped (logged)" in stderr):
        return TransportOutcome("failed", reason=SESSION_ABSENT)
    if rc == result.returncode == 4:
        for line, reason in _REFUSALS.items():
            if line in stderr:
                return TransportOutcome("failed", reason=reason)
    if idle_only and rc == result.returncode == 75 and b"pane_send: payload NOT sent to " in stderr:
        return TransportOutcome("failed", reason=NOT_IDLE["taken"])
    if rc == result.returncode == 3:
        for line, reason in _UNSUBMITTED.items():
            if line in stderr:
                return TransportOutcome("unknown", digest, length, 3, reason)
    return TransportOutcome("unknown", digest, length, result.returncode,
                            "native submission did not complete with a valid success result")


@dataclass(frozen=True)
class EnterRepairOutcome:
    """One look at the recipient's box, and whether one Enter followed it.

    verdict is pane_state.held_delivery's (text, chip, tail, busy, not-held, not-shown, glued,
    chips, chip-lines, chip-unproven, tail-unproven), ``compacting`` while a compaction
    lease names the bot (nothing is read or pressed), ``changed`` when the box no longer
    holds what an earlier look matched, or ``unknown`` when the pane could not be read or
    the native call failed. match names what was matched (``text``, ``tail``, or
    ``chip#N`` with the chip's number) so a later look can require the same; pressed is
    true only when the Enter keystroke itself was sent."""
    verdict: str
    pressed: bool
    match: str | None = None
    reason: str | None = None


_VERDICTS = frozenset({"text", "chip", "tail", "busy", "not-held", "not-shown", "glued", "chips",
                       "chip-lines", "chip-unproven", "tail-unproven", "compacting", "changed",
                       "unknown", "copy-mode", "mode-not-left"})

# Why an Enter was not pressed after a look matched, for the verdicts that
# name a pane left in a tmux mode (#3301).
_REPAIR_REASONS = {
    "unknown": "pane could not be read",
    "copy-mode": "pane was in tmux copy mode with a client attached; no Enter pressed",
    "mode-not-left": "pane stayed in a tmux mode after a cancel; no Enter pressed",
}


def press_held_enter(package: PackageResources, destination: TransportDestination, *,
                     message_id: str, expect: str | None = None, before: str | None = None,
                     timeout: float = 15, runner=None) -> EnterRepairOutcome:
    """Press ONE Enter in the recipient's box when it holds this message.

    Never sends the payload, never a second key, and nothing at all while a
    compaction lease names the bot (verdict ``compacting``, #1053 build PR 6).
    ``expect`` is an earlier look's match: this look presses only if it matches
    the same. ``before`` is read_box's answer from just before the send: a lone
    paste chip carries no message id, and a box whose first rows are out of view
    (a tail) cannot be read whole, so either is pressed only when the box was
    ``empty`` then. The operation owner
    decides whether a second look is due. The same fixed native environment as
    send(): no inherited shell state, the Plane unreachable from the native side
    (the owner records the repair), the exact =session: target."""
    if not isinstance(destination, TransportDestination):
        raise ValueError("a frozen TransportDestination is required")
    if not isinstance(message_id, str) or not re.fullmatch(ID_PATTERNS["msg"], message_id):
        raise ValueError("canonical message ID required")
    if destination.agent_cli != "claude":
        # A Claude paste chip cannot prove that Codex holds this message.
        return EnterRepairOutcome("unknown", False, reason="terminal repair unavailable")
    if expect is not None and not re.fullmatch(r"text|tail|chip#[0-9]+", expect):
        raise ValueError("expect names an earlier match: text, tail or chip#N")
    if before is not None and before not in _BOX_STATES:
        raise ValueError("before is read_box's answer: empty, held or unknown")
    if isinstance(timeout, bool) or not 0 < timeout <= 60:
        raise ValueError("repair timeout must be finite and in (0, 60]")
    if not package.native.is_absolute() or not package.native.is_dir() or not _PANE_SEND.is_file():
        return EnterRepairOutcome("unknown", False, reason="selected native helper unavailable")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_EMIT_DISABLED": "1"}
    command = [sys.executable, "-I", "-S", "-X", "utf8", str(_PANE_SEND), "repair",
               destination.socket, destination.session, message_id, expect or "", before or "",
               str(package.native / "compaction-slot.py")]
    try:
        result = (runner or _run)(command, input=b"", env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # The keystroke may or may not have gone: report what was printed, never guess.
        line = _repair_line(exc.output)
        if line is None:
            return EnterRepairOutcome("unknown", False, reason="native repair timed out")
        return EnterRepairOutcome(*line)
    except (OSError, _StartedFailure):
        return EnterRepairOutcome("unknown", False, reason="native repair could not run")
    line = _repair_line(result.stdout)
    if line is None:
        return EnterRepairOutcome("unknown", False, reason="native repair gave no valid result")
    verdict, pressed, match = line
    return EnterRepairOutcome(verdict, pressed, match,
                              _REPAIR_REASONS.get(verdict))


_BOX_STATES = frozenset({"empty", "held", "unknown"})


def read_box(package: PackageResources, destination: TransportDestination, *,
             timeout: float = 5, runner=None, busy: bool = False) -> str:
    """``empty`` when the recipient's box holds no text before a send, ``held`` when
    it does, ``unknown`` when it could not be read. The owner reads it just before
    its send and hands it to press_held_enter: a lone paste chip afterwards can then
    only be this send's, or a sender's racing between the read and the keystrokes.
    With ``busy`` it answers ``busy`` first while a turn runs, for a sender that types
    only into an idle pane; without it, a running turn changes nothing."""
    state = _look(package, destination, timeout=timeout, runner=runner)
    return state.box(busy=busy) if state is not None else "unknown"


def place_for_a_message(package: PackageResources, destination: TransportDestination, *,
                        timeout: float = 5, runner=None) -> str:
    """What the recipient's screen offers a message: ``empty`` only for an empty input box
    that is on it, ``held`` for one with text, ``menu`` for a menu or a question, ``none``
    when no box is there (a start, a sign-in, a shell), ``unknown`` without a session or
    when it could not be read. Reads only."""
    state = _look(package, destination, timeout=timeout, runner=runner)
    return state.place if state is not None else "unknown"


def box_after_a_send(package: PackageResources, destination: TransportDestination, bot_dir: Path, *,
                     timeout: float = 5, runner=None) -> str:
    """A missing receipt can rely on the watchdog only for a box it would page about."""
    state = _look(package, destination, timeout=timeout, runner=runner)
    if state is None or state.place == "menu":
        return "unknown"
    if state.place == "empty":
        return "emptybusy" if state.busy else "empty"
    if not state.held:
        return "unknown"
    # Match the first assignment used by fleet-pulse. Only literal zero disables the page.
    try:
        with (bot_dir / "bot.conf").open("rb") as conf:
            for line in conf:
                key, _, value = line.removeprefix(b"export ").partition(b"=")
                if key == b"OBSERVABILITY_INPUT_HELD_THRESHOLD":
                    if re.fullmatch(rb"""(?:0+(?:\s.*)?|'0+'|"0+")""", value.rstrip(b"\n")):
                        return "unpaged"
                    break
    except OSError:
        pass  # fleet-pulse uses its default threshold
    return "heldbusy" if state.busy else "held"


def at_rest(package: PackageResources, destination: TransportDestination, *, timeout: float = 5, runner=None) -> bool:
    """Is the exact session ready for a message, including after a failed turn?"""
    state = _look(package, destination, timeout=timeout, runner=runner)
    return state is not None and state.at_rest


def _look(package, destination, *, timeout, runner) -> pane_state.PaneState | None:
    """Read only the frozen private session. Both capture forms share one deadline."""
    if not isinstance(destination, TransportDestination):
        raise ValueError("a frozen TransportDestination is required")
    if isinstance(timeout, bool) or not 0 < timeout <= 30:
        raise ValueError("box read timeout must be finite and in (0, 30]")
    if not package.native.is_absolute() or not package.native.is_dir():
        return None
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_EMIT_DISABLED": "1"}
    command = ["tmux", "-L", destination.socket, "capture-pane", "-t", f"={destination.session}:", "-p"]
    deadline = time.monotonic() + timeout

    def capture(*flags):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        result = (runner or _run)([*command, *flags], input=b"", env=env, timeout=remaining)
        return result.stdout if not result.returncode else None

    try:
        if destination.agent_cli == "codex":
            return codex_pane.read(capture)
        return pane_state.read(capture)
    except (subprocess.TimeoutExpired, OSError, _StartedFailure):
        return None


def _repair_line(output: bytes | None) -> tuple[str, bool, str | None] | None:
    found = re.fullmatch(rb"repair-v1\t([a-z-]+)\t([01])\t(-|text|tail|chip#[0-9]+)\n", output or b"")
    if not found or found.group(1).decode() not in _VERDICTS:
        return None
    match = found.group(3).decode()
    return found.group(1).decode(), found.group(2) == b"1", None if match == "-" else match
