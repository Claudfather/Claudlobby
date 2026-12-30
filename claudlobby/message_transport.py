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
Enter only when ``held_delivery_match`` finds this message there: its text, or one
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
``compaction_lease`` is the one read: it runs the reader that
lib-common's compaction_lease_left runs, the same text, so the two cannot differ.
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

from .phase_timing import phase
from .plane.ids import ID_PATTERNS
from .standalone.resources import PackageResources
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

    def __post_init__(self):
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


# The transport's reason when the recipient's session is not there at all. A planned
# restart holds exactly this failure (planned_restart), so it is named once, here.
SESSION_ABSENT = "native session precheck dropped the send"
# Its reason when a compaction outlived the wait of a send that can be repeated (#3041).
COMPACTING = "recipient was still compacting after the wait; nothing was sent"


@dataclass(frozen=True)
class TransportOutcome:
    status: Literal["submitted", "failed", "unknown"]
    wire_sha256: str | None = None
    wire_bytes: int | None = None
    native_returncode: int | None = None
    reason: str | None = None


# All data crosses positional argv or stdin. The selected helper alone sanitizes,
# chunks, appends the tracked trailer and computes the pre-trailer wire proof.
# EXIT reports its globals even on a failed chunk. Its own cleanup remains owned
# by lib-common; no payload or trace file is created by this adapter.
_SCRIPT = r'''
set -euo pipefail
. "$1" >/dev/null
_transport_result() {
    local rc=$?
    trap - EXIT
    printf 'transport-v1\tresult\t%s\t%s\t%s\n' "$rc" "${PLANE_WIRE_SHA256:-}" "${PLANE_WIRE_BYTES:-}"
    _lc_cleanup >/dev/null 2>&1
    exit "$rc"
}
trap _transport_result EXIT
body=''
IFS= read -r -d '' body || :
printf 'transport-v1\tinvoked\n'
bot_tmux_send "$2" "=$3:" "$body" >&2
'''


class _StartedFailure(RuntimeError):
    """The process existed; a failed observation is not a no-effect proof."""


def _run(command, *, input, env, timeout):
    """Bound the shell and all its native children, including cleanup waits."""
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


# The reader lib-common's compaction_lease_left runs (#1053, build PR 6),
# character for character (tests/test_delivery_during_compaction.py pins it): the
# host compaction slot's own status(), asked about one bot. argv: the slot
# script, the fleet, the bot. One line on stdout, always: `held <seconds left>`,
# `free`, or `unreadable <why>`. The CLI runs it with no shell, so a delivery
# starts no second copy of the native helper.
_COMPACTION_LEASE_PY = '''# compaction-lease (#1053)
import importlib.util, sys
def answer(path, fleet, bot):
    spec = importlib.util.spec_from_file_location("compaction_slot", path)
    slot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(slot)
    out = slot.status()[1]
    lease = out.get("lease") or {}
    if out.get("state") != "held" or (lease.get("fleet"), lease.get("bot")) != (fleet, bot):
        return "free"
    left = lease.get("left_s")
    return "held %.1f" % (left if isinstance(left, (int, float)) else 0.0)
try:
    print(answer(*sys.argv[1:4]))
except Exception as e:
    print("unreadable %s: %s" % (type(e).__name__, " ".join(str(e).split())[:200]))
'''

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
    command = [sys.executable or "python3", "-I", "-S", "-c", _COMPACTION_LEASE_PY, str(slot),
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
    b"pane_send: recipient-input-held; no payload or Enter was sent\n":
        "recipient input already held text; nothing was sent",
    b"pane_send: recipient-stopping; no payload or Enter was sent\n":
        "a stop is on record for the recipient (see its bot status); nothing was sent",
    b"pane_send: recipient-menu-open; no payload or Enter was sent\n":
        "recipient pane showed a menu; nothing was sent",
    b"pane_send: recipient-first-use; no payload or Enter was sent\n":
        "recipient waits at one of Claude's first-use screens (see its bot status); nothing was sent",
    b"pane_send: recipient-copy-mode; no payload or Enter was sent\n":
        "recipient pane was in tmux copy mode with a client attached; nothing was sent",
    b"pane_send: recipient-mode-not-left; no payload or Enter was sent\n":
        "recipient pane stayed in a tmux mode after a cancel; nothing was sent",
    b"pane_send: recipient-busy; no payload or Enter was sent\n": NOT_IDLE["busy"],
    b"pane_send: recipient-unreadable; no payload or Enter was sent\n": NOT_IDLE["unknown"],
}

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
         idle_only: bool = False, repeatable: bool = False) -> TransportOutcome:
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
    Null bytes cannot cross Bash's string boundary and are refused before effects.
    PANE_SEND_VERIFY_TICKS=0 disables both post-send Enter and blind-payload
    repairs. Native chunk/settle defaults remain intact; readiness/health admission
    and the receipt-gated idle Enter repair (press_held_enter) belong to the
    operation owner.
    Before the native call it waits while a compaction lease names the
    destination's bot (_await_compaction, at most 60 s; ``lease`` stands in for
    compaction_lease), then while a start still has its own first input to type
    (_await_start, within the same 60 s). A start that takes longer fails the send as
    a missing session does. ``timeout`` bounds the native call alone, not those waits.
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
    native = package.native / "lib-common.sh"
    if not native.is_absolute() or not native.is_file():
        return TransportOutcome("failed", reason="selected native helper unavailable")
    # No inherited shell startup/functions, tool overrides, trace/output paths,
    # recording controls or transport IDs. The adapter owns these exact controls.
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_MSG_ID": message_id or "",
           "PLANE_EMIT_DISABLED": "1", "PANE_SEND_VERIFY_TICKS": "0"}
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
    command = ["/bin/bash", "--noprofile", "--norc", "-c", _SCRIPT, "message-transport",
               str(native), destination.socket, destination.session]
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

    verdict is held_delivery_match's (text, chip, tail, busy, not-held, not-shown, glued,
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


# Read the exact pane, ask the shipped predicate, and press one Enter on its
# text/chip/tail verdict only, and, when an earlier look is named ($5), only if this
# look matches the same thing: the same message's text, or the same chip number
# (a chip's "+N lines" can drop by one once a first Enter strips a kept CR).
_REPAIR_SCRIPT = r'''
set -uo pipefail
. "$1" >/dev/null 2>&1 || { printf 'repair-v1\tunknown\t0\t-\n'; exit 3; }
_repair_look_and_press() {
    local pane verdict ok match pressed left why
    # #1053 (build PR 6): no Enter while a compaction lease names the bot. With
    # text in its box a compacting pane draws no busy hint, so the look below
    # could read it idle.
    if compaction_lease_left "$FLEET_NAME" "$3" >/dev/null 2>&1; then
        printf 'repair-v1\tcompacting\t0\t-\n'; return 0
    fi
    pane=$(pane_capture "$2" "=$3:" 2>/dev/null) || { printf 'repair-v1\tunknown\t0\t-\n'; return 3; }
    verdict=$(held_delivery_match "$pane" "$4" "${6:-}") && ok=1 || ok=0
    match=-
    if [ "$ok" = 1 ]; then
        match="$verdict"
        if [ "$verdict" = chip ]; then
            match="chip$(_held_box_squeezed "$(_held_box_region "$pane")" | LC_ALL=C sed -nE 's/^[[]Pastedtext(#[0-9]+).*/\1/p')"
        fi
        if [ -n "${5:-}" ] && [ "$match" != "$5" ]; then verdict=changed; ok=0; fi
    fi
    pressed=0
    if [ "$ok" = 1 ]; then
        # #3301: a pane in a tmux mode gives the Enter to the mode's key table.
        # Left first when no client is attached; otherwise no Enter, and the
        # verdict names why (an unreadable look is `unknown`, as for the capture).
        left=0; why=$(_pane_leave_mode "$2" "=$3:") || left=$?
        if [ "$left" = 0 ]; then
            bot_tmux "$2" send-keys -t "=$3:" Enter >/dev/null 2>&1 && pressed=1
        elif [ "$left" = 4 ]; then
            case "$why" in recipient-copy-mode) verdict=copy-mode ;; *) verdict=mode-not-left ;; esac
        else
            verdict=unknown
        fi
    fi
    printf 'repair-v1\t%s\t%s\t%s\n' "${verdict:-unknown}" "$pressed" "$match"
}
# The look and its Enter hold the pane's send lock (#2036), so no other sender
# types between them and the Enter never lands inside another sender's chunks.
# The wait, 5 s, covers a send in flight (a 4 KB one holds the lock about 2 s)
# inside this call's own 15 s bound. Refused, it looks at nothing and presses
# nothing.
rc=0
_pane_with_send_lock enter 5 "$2" "$3" _repair_look_and_press "$@" || rc=$?
[ "$rc" -ne 75 ] || printf 'repair-v1\tunknown\t0\t-\n'
_lc_cleanup >/dev/null 2>&1
[ "$rc" -ne 3 ] || exit 3
exit 0
'''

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
    if expect is not None and not re.fullmatch(r"text|tail|chip#[0-9]+", expect):
        raise ValueError("expect names an earlier match: text, tail or chip#N")
    if before is not None and before not in _BOX_STATES:
        raise ValueError("before is read_box's answer: empty, held or unknown")
    if isinstance(timeout, bool) or not 0 < timeout <= 60:
        raise ValueError("repair timeout must be finite and in (0, 60]")
    native = package.native / "lib-common.sh"
    if not native.is_absolute() or not native.is_file():
        return EnterRepairOutcome("unknown", False, reason="selected native helper unavailable")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_EMIT_DISABLED": "1"}
    command = ["/bin/bash", "--noprofile", "--norc", "-c", _REPAIR_SCRIPT, "message-enter-repair",
               str(native), destination.socket, destination.session, message_id, expect or "",
               before or ""]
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


# One read of the recipient's box just before a send (#2105, chip identity): does
# it already hold text, a person's or an earlier delivery's? The same exact pane
# and the send's own held test (pane_is_held, or pane_box_end_held for a box whose
# prompt line is out of view) as the repair's look. Nothing is sent. Asked with
# busy ($4), it answers busy first while the shared pane_is_busy sees a running
# turn; asked without, its answer is the same whether a turn runs or not.
_BOX_SCRIPT = r'''
set -uo pipefail
. "$1" >/dev/null 2>&1 || { printf 'box-v1\tunknown\n'; exit 3; }
pane=$(pane_capture "$2" "=$3:" 2>/dev/null) || { printf 'box-v1\tunknown\n'; _lc_cleanup >/dev/null 2>&1; exit 3; }
if [ "${4:-}" = busy ] && pane_is_busy "$pane"; then printf 'box-v1\tbusy\n'
elif pane_is_held "$pane" || pane_box_end_held "$pane"; then printf 'box-v1\theld\n'; else printf 'box-v1\tempty\n'; fi
_lc_cleanup >/dev/null 2>&1
exit 0
'''

_BOX_STATES = frozenset({"empty", "held", "unknown"})

# One look for a sender that tries again by itself (application_questions.py), so that it types and records nothing
# while the screen is no place for a message. Stricter than _BOX_SCRIPT: "empty" needs Claude Code's own box on the
# screen, a prompt line with the box's rule right under it.
_PLACE_LOOK = r'''
set -uo pipefail
. "$1" >/dev/null 2>&1 || { printf 'box-v1\tunknown\n'; exit 3; }
pane=$(pane_capture "$2" "=$3:" 2>/dev/null) || { printf 'box-v1\tunknown\n'; _lc_cleanup >/dev/null 2>&1; exit 3; }
region=$(pane_input_region "$pane")
under=${region#*$'\n'}
if pane_is_menu "$pane"; then place=menu
elif pane_box_end_held "$pane"; then place=held
else
    case "$under" in
        ──*) if pane_is_held "$pane"; then place=held; else place=empty; fi ;;
        *) if [[ "$region" == *$'\n'──* ]]; then place=held; else place=none; fi ;;
    esac
fi
'''

_PLACE_SCRIPT = _PLACE_LOOK + r'''
printf 'box-v1\t%s\n' "$place"
_lc_cleanup >/dev/null 2>&1
exit 0
'''

# One look after a send, for a sender whose receipt is not there yet (commands/task_recheck.py). "Empty" is
# _PLACE_LOOK's. "Held" is keepalive's own test for data/.held, from which fleet-pulse pages input_held, and
# "unpaged" the same box where that page is off.
_AFTER_SCRIPT = _PLACE_LOOK + r'''
box=unknown
case "$place" in
    empty) box=empty ;;
    menu) ;;
    *)
        if pane_is_held "$pane" || pane_box_end_held "$pane"; then
            box=held
            threshold=$(bot_conf_get "$4" OBSERVABILITY_INPUT_HELD_THRESHOLD 300)
            case "$threshold" in
                *[!0-9]*) ;;
                *) [ "$threshold" -ne 0 ] || box=unpaged ;;
            esac
        fi ;;
esac
case "$box" in empty|held) ! pane_is_busy "$pane" || box=${box}busy ;; esac
printf 'box-v1\t%s\n' "$box"
_lc_cleanup >/dev/null 2>&1
exit 0
'''


def read_box(package: PackageResources, destination: TransportDestination, *,
             timeout: float = 5, runner=None, busy: bool = False) -> str:
    """``empty`` when the recipient's box holds no text before a send, ``held`` when
    it does, ``unknown`` when it could not be read. The owner reads it just before
    its send and hands it to press_held_enter: a lone paste chip afterwards can then
    only be this send's, or a sender's racing between the read and the keystrokes.
    With ``busy`` it answers ``busy`` first while a turn runs, for a sender that types
    only into an idle pane; without it, a running turn changes nothing."""
    if not isinstance(destination, TransportDestination):
        raise ValueError("a frozen TransportDestination is required")
    if isinstance(timeout, bool) or not 0 < timeout <= 30:
        raise ValueError("box read timeout must be finite and in (0, 30]")
    answer = _look(package, destination, _BOX_SCRIPT, *(["busy"] if busy else []), timeout=timeout, runner=runner)
    return answer if answer in _BOX_STATES or (busy and answer == "busy") else "unknown"


def place_for_a_message(package: PackageResources, destination: TransportDestination, *,
                        timeout: float = 5, runner=None) -> str:
    """What the recipient's screen offers a message: ``empty`` only for an empty input box
    that is on it, ``held`` for one with text, ``menu`` for a menu or a question, ``none``
    when no box is there (a start, a sign-in, a shell), ``unknown`` without a session or
    when it could not be read. Reads only."""
    answer = _look(package, destination, _PLACE_SCRIPT, timeout=timeout, runner=runner)
    return answer if answer in ("empty", "held", "menu", "none") else "unknown"


def box_after_a_send(package: PackageResources, destination: TransportDestination, bot_dir: Path, *,
                     timeout: float = 5, runner=None) -> str:
    """What the recipient's input box shows after a send: ``empty`` or ``held``, or ``emptybusy`` or
    ``heldbusy`` while a turn runs. ``unpaged`` is a held box of a bot whose input_held page is off
    (``bot_dir``'s bot.conf). ``unknown`` is everything else: a menu, no box, a box that cannot be told
    from other text, a screen that could not be read. Reads only."""
    answer = _look(package, destination, _AFTER_SCRIPT, str(bot_dir), timeout=timeout, runner=runner)
    return answer if answer in ("empty", "emptybusy", "held", "heldbusy", "unpaged") else "unknown"


_REST_SCRIPT = r'''
set -uo pipefail
. "$1" >/dev/null 2>&1 || { printf 'box-v1\tunknown\n'; exit 3; }
pane=$(pane_capture "$2" "=$3:" 2>/dev/null) || { printf 'box-v1\tunknown\n'; _lc_cleanup >/dev/null 2>&1; exit 3; }
rest=no
if pane_at_rest "$pane"; then
    rest=yes
elif [ "$(pane_compact_ready "$pane")" = no_prompt ]; then
    # After a failed turn the empty box asks for a message, and a message is what goes in here.
    box=$(pane_input_region "$pane")
    case "${box%%$'\n'*}" in
        *'Resend your message to try again'*|*'Send a message to try again'*) rest=yes ;;
    esac
fi
printf 'box-v1\t%s\n' "$rest"
_lc_cleanup >/dev/null 2>&1
exit 0
'''


def at_rest(package: PackageResources, destination: TransportDestination, *, timeout: float = 5, runner=None) -> bool:
    """Does the recipient wait at an empty input box, with no turn running and no menu? The box that asks
    for a message after a failed turn is empty too. A pane that cannot be read does not. Reads only."""
    return _look(package, destination, _REST_SCRIPT, timeout=timeout, runner=runner) == "yes"


def _look(package, destination, script, *arguments, timeout, runner):
    """The one word a script prints about the recipient's pane, or ``unknown``."""
    native = package.native / "lib-common.sh"
    if not native.is_absolute() or not native.is_file():
        return "unknown"
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
           "LC_ALL": "C", "CLAUDLOBBY_ROOT": str(destination.root),
           "FLEET_NAME": destination.fleet, "TMUX_TMPDIR": str(destination.tmux_tmpdir),
           "TMPDIR": str(destination.tmux_tmpdir), "PLANE_EMIT_DISABLED": "1"}
    command = ["/bin/bash", "--noprofile", "--norc", "-c", script, "message-box-read",
               str(native), destination.socket, destination.session, *arguments]
    try:
        result = (runner or _run)(command, input=b"", env=env, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError, _StartedFailure):
        return "unknown"
    found = re.fullmatch(rb"box-v1\t([a-z]+)\n", result.stdout or b"")
    return found.group(1).decode() if found else "unknown"


def _repair_line(output: bytes | None) -> tuple[str, bool, str | None] | None:
    found = re.fullmatch(rb"repair-v1\t([a-z-]+)\t([01])\t(-|text|tail|chip#[0-9]+)\n", output or b"")
    if not found or found.group(1).decode() not in _VERDICTS:
        return None
    match = found.group(3).decode()
    return found.group(1).decode(), found.group(2) == b"1", None if match == "-" else match
