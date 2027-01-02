"""One message submission to a frozen tmux target, bounded by message_transport."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time

if __name__ == "__main__":
    # Isolated workers ignore PYTHONDONTWRITEBYTECODE. Keep the managed checkout clean.
    sys.dont_write_bytecode = True
    # -I -S excludes the working directory, site packages and this script's directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "standalone"

from . import compaction_lease, pane_state
from .codex_pane import CodexReader
from .pane_lock import acquire
from .pane_process import matches_pattern

CHUNK_BYTES = 400
CHUNK_SETTLE = 0.15


def sanitize(text: str) -> str:
    """Strip terminal controls without merging words across line breaks."""
    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", text).rstrip("\n")
    return re.sub(r"[\x00-\x20\x7f]+", " ", text)


def _wire(text: str, message_id: str) -> tuple[str, str, str]:
    """Prove exactly the sanitized bytes received before the routing trailer."""
    payload = sanitize(text)
    if not message_id:
        return payload, "", ""
    wire = payload.encode(errors="surrogateescape")
    return (payload + f"\n⟦plane:{message_id}⟧",
            "sha256:" + hashlib.sha256(wire).hexdigest(), str(len(wire)))


def _chunks(wire: bytes, limit: int = CHUNK_BYTES):
    """Bound each tmux paste by bytes. Identical adjacent pastes may be dropped."""
    start = 0
    previous = b""
    while start < len(wire):
        end = min(start + limit, len(wire)) if limit > 0 else len(wire)
        while True:
            cut = end
            # A valid UTF-8 character has at most three continuation bytes.
            # Always make progress with malformed bytes or a one-byte probe cap.
            while start < cut < len(wire) and end - cut <= 3 and wire[cut] & 0xc0 == 0x80:
                cut -= 1
            if cut == start or end - cut > 3:
                cut = end
            chunk = wire[start:cut]
            if chunk != previous or cut == start + 1:
                break
            end = cut - 1
        # Even with -l and --, tmux parses a final semicolon as a command separator.
        yield chunk[:-1] + b"\\;" if chunk.endswith(b";") else chunk
        previous = chunk
        start = cut


def _type_locked(keys, wire: bytes, limit=CHUNK_BYTES, settle=CHUNK_SETTLE):
    """Type once under the caller's lock. A failed chunk leaves the earlier bytes unsubmitted."""
    chunks = list(_chunks(wire, limit))
    sent = 0
    for index, chunk in enumerate(chunks):
        if index:
            time.sleep(settle)
        if not (keys("-l", "--", chunk) if limit else keys(chunk)):
            print(f"pane_send: chunk {index + 1} of {len(chunks)} failed -- {sent} bytes left unsubmitted in the box",
                  file=sys.stderr)
            return index + 1, len(chunks), sent
        sent += len(chunk) - int(chunk.endswith(b";"))
    return None


def _run_tmux(tmux, socket, target, action, *args):
    command = [tmux, "-L", socket] if socket is not None else [tmux]
    result = subprocess.run([*command, action, "-t", target, *args],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return result.stdout if result.returncode == 0 else None


def _recipient_exists(tmux, socket, target, emit=None):
    """A cross-bot send must never fall back to the sender's default socket."""
    if socket:
        try:
            if _run_tmux(tmux, socket, target, "has-session") is not None:
                return True
        except OSError:
            if not emit:
                raise  # The CLI reports an interrupted native call as unknown.
        reason, detail = "no-session", f"session '{target}' not found on socket '{socket}'"
    else:
        reason, detail = "no-socket", f"no socket resolved for session '{target}'"
    if emit:
        emit("send_miss", reason, socket=socket)
    print(f"bot_tmux_send: {detail} — send dropped (logged)", file=sys.stderr)
    return False


def _wait_box(capture, ticks, interval):
    """An unreadable or occupied pane never licenses a blind resend."""
    for _ in range(int(ticks)):
        raw = capture()
        if raw is None:
            return "unverified"
        verdict = pane_state.input_draw(raw.decode(errors="surrogateescape"))
        if verdict:
            return verdict
        time.sleep(float(interval))
    return "never-drawn"


@dataclass(frozen=True)
class Pane:
    socket: str
    session: str
    tmux: str = "tmux"

    @property
    def target(self):
        return f"={self.session}:"

    def run(self, action, *args):
        return _run_tmux(self.tmux, self.socket, self.target, action, *args)

    def capture(self, *flags):
        return self.run("capture-pane", "-p", *flags)


@contextmanager
def send_lock(root: Path, pane: Pane, *, repair=False, look=False, emit=None, what="payload", required=False):
    """Hold one lock from the first observation until the last keystroke."""
    # A script can name the same target as bot, =bot: or bot:window.pane.
    # Match the watchdog's byte-wise filename even for a non-ASCII socket.
    session = pane.session.removeprefix("=").split(":", 1)[0]
    key = os.fsencode(f"{pane.socket or 'default'}--{session}")[:200]
    name = re.sub(rb"[^A-Za-z0-9._-]", b"_", key).decode() + ".lock"
    directory = os.environ.get("PANE_SEND_LOCK_DIR") if emit else None
    path = Path(directory or root / "state/pane-send") / name
    wait = "5" if repair or look else os.environ.get("PANE_SEND_LOCK_WAIT_S", "60")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]*)?|\.[0-9]+", wait):
        wait = "60"
    owner = os.environ["PANE_LOCK_OWNER"] if emit else "bot=? door=message-transport"
    if repair:
        what = "enter"
    fd = None
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
            info = None if look else f"{owner} what={what}"
            acquired = acquire(fd, float(wait), os.getpid(), info)
        except OSError as exc:
            if look:
                raise  # Never declare the pane safe to stop without its lock.
            # As in _pane_with_send_lock, an unavailable lock is distinct from
            # contention. Never run the body a second time after an I/O error.
            if required:
                print(f"pane_send: recipient lock unavailable for {pane.target}", file=sys.stderr)
                yield False
                return
            print(f"pane_send: sending to {pane.target} WITHOUT its send lock: {exc}", file=sys.stderr)
            if emit:
                emit("send_unlocked", "lock-unavailable", what=what, detail=str(exc))
        else:
            if look:
                yield acquired
                return
            if not acquired:
                try:
                    holder = os.pread(fd, 1024, 0).decode(errors="replace").strip()
                except OSError:
                    holder = ""
                print(f"pane_send: {what} NOT sent to {pane.target} (socket {pane.socket}): "
                      f"recipient-lock-timeout after {wait}s, holder: {holder or 'unknown'}", file=sys.stderr)
                if emit:
                    emit("send_miss", "recipient-lock-timeout", what=what, waited_s=wait, holder=holder)
                yield False
                return
        yield True
    finally:
        if fd is not None:
            os.close(fd)


def _stopping(root: Path, socket: str) -> bool:
    if not socket or os.environ.get("PANE_SEND_ACCEPTED") == "1":
        return False  # An accepted delivery is already owed to this recipient.
    try:
        request = (root / "state" / "stop-requests" / (socket + ".json")).read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return b'"waits_for": "team"' not in request


def _observe(what, tmux, socket, target, *options):
    """Match the CLI's styled input read. Status probes use plain text."""
    capture = partial(_run_tmux, tmux, socket or None, target, "capture-pane", "-p")
    if what == "capture":
        frame = pane_state.read_frame(lambda *flags: capture(*flags, *options))
        if frame is None:
            return 1
        sys.stdout.buffer.write(frame.encode())
        return 0

    raw = capture()
    if raw is None:
        return 1
    if what == "busy":
        # Only the last ten rows count. Older activity in the transcript is immaterial.
        frame = b"\n".join(raw.splitlines()[-10:]).decode(errors="replace").rstrip("\n")
        return 0 if pane_state.is_busy(frame) or _configured_busy(frame) else 1

    screen = pane_state.first_use_screen(raw.decode(errors="replace").splitlines())
    if not screen:
        return 1
    print(screen)
    return 0


@dataclass(frozen=True)
class ClaudeReader:
    """Both observations use the selected pane's capture function under its lock."""

    busy_patterns: str = ""
    interval: float = 0.2

    def refusal(self, capture, idle_only):
        frame = pane_state.read_frame(capture)
        if frame is None:
            time.sleep(self.interval)
            frame = pane_state.read_frame(capture)
            if frame is None:
                return "recipient-unreadable"
        # Preserve the operator's POSIX expressions. Ordinary sends need no grep.
        if idle_only and matches_pattern(frame, self.busy_patterns):
            return "recipient-busy"
        return pane_state.classify(frame).refusal(idle_only)

    @staticmethod
    def shown(capture, payload):
        frame = pane_state.read_frame(capture)
        if frame is None:
            return None
        return pane_state.shows_payload_end(frame, payload)


def _leave_mode(run, *, unattended=False):
    """Under the recipient lock, leave one unattended mode and verify none remain."""
    status = run("display-message", "-p", "#{pane_in_mode} #{session_attached}")
    mode, _, attached = (status or b"").strip().partition(b" ")
    if unattended:
        if not attached.isdigit():
            return "recipient-unreadable"
        if attached != b"0":
            return "client_attached"
    if mode == b"0":
        return None
    if not mode.isdigit() or not attached.isdigit():
        return "recipient-unreadable"
    if int(attached):
        return "recipient-copy-mode"
    run("send-keys", "-X", "cancel")
    if (run("display-message", "-p", "#{pane_in_mode}") or b"").strip() != b"0":
        return "recipient-mode-not-left"
    return None


def _wait_shown(capture, payload, reader, ticks, interval, recover):
    """A cold start can lose one pre-draw paste. A transcript echo rules out retyping."""
    for tick in range(ticks):
        if tick:
            time.sleep(interval)
        if recover is not None:
            frame = pane_state.read_frame(capture)
            if frame is None:
                return None
            draw = pane_state.payload_draw(frame, payload, blind=True)
            if draw == "shown":
                return True
            if draw == "retype" and not recover():
                return False
            if draw in ("seen", "retype"):
                recover = None
        else:
            shown = reader.shown(capture, payload)
            if shown is not False:
                return shown
    return False


def _after_enter(capture, payload, ticks, interval, start, box, trace):
    """Only a last, readable match licenses another Enter. Never retype after Enter."""
    verdict = "unknown"
    for tick in range(start + 1, start + ticks + 1):
        time.sleep(interval)
        frame = pane_state.read_frame(capture)
        if frame is None:
            verdict = "unknown"
            continue
        if trace:
            # Record the raw capture for offline replay. Failure cannot change the send.
            try:
                (Path(trace) / f"tick-{tick}.pane").write_bytes(frame.rstrip("\n").encode())
                with (Path(trace) / "ticks.tsv").open("a") as log:
                    log.write(f"{tick}\t{box}\n")
            except OSError:
                pass
        if pane_state.pending_payload(frame, payload) != "held":
            return "submitted"
        verdict = "held"
    return verdict


def _finish_locked(run, capture, reader, target, payload, *, shown_ticks=50, interval=0.2,
                   box="", verify=0, tries=1, trace="", recover=None, emit=None):
    """Only verified command sends can press Enter again on visibly held input."""
    shown = _wait_shown(capture, payload, reader, shown_ticks, interval, recover)
    if shown is False:
        if emit:
            emit("send_unsubmitted", "payload-not-shown", box=box)
        print(f"pane_send: {target} never showed the typed payload, so the Enter was withheld "
              "and nothing was submitted; the text may still arrive in its box, unsubmitted", file=sys.stderr)
        return 3

    for attempt in range(1, max(1, tries) + 1):
        reason = _leave_mode(run) if shown else "recipient-unreadable"
        if reason:
            if emit:
                emit("send_unsubmitted", reason)
            print(f"pane_send: {reason}; payload typed, Enter not pressed", file=sys.stderr)
            return 3
        if attempt > 1 and emit:
            emit("send_retry", "enter-swallowed", enter=attempt)
        if run("send-keys", "Enter") is None and attempt == 1:
            return 1
        if not verify:
            return 0
        verdict = _after_enter(capture, payload, verify, interval, (attempt - 1) * verify, box, trace)
        if verdict == "unknown":
            # Reporting a miss would invite the caller to send a second copy.
            print(f"pane_send: {target} could not be read after the Enter, so whether it took the text is not known",
                  file=sys.stderr)
            return 0
        if verdict == "submitted":
            return 0
    if emit:
        emit("send_unsubmitted", "payload-still-in-box", enters=attempt)
    print(f"pane_send: {target} still showed the payload after every Enter ({attempt} in all), "
          "so it was not submitted; it is in the box, unsubmitted", file=sys.stderr)
    return 3


def _preflight(run, capture, reader, idle_only, interval=0.2):
    reason = reader.refusal(capture, idle_only)
    if reason:
        return reason
    reason = _leave_mode(run)
    if reason == "recipient-unreadable":
        time.sleep(interval)
        reason = _leave_mode(run)
    return reason


def _send_locked(root, pane, payload, reader, *, verify=0, tries=1):
    if _stopping(root, pane.socket):
        print("pane_send: recipient-stopping; no payload or Enter was sent", file=sys.stderr)
        return 4
    return _submit_locked(pane.run, pane.capture, reader, pane.target, payload.encode(),
                          verify=verify, tries=tries)


def _submit_locked(run, capture, reader, target, wire, *, limit=CHUNK_BYTES, gap=CHUNK_SETTLE,
                   settle=0.3, box="", shown=50, verify=0, tries=1, interval=0.2, trace="", emit=None):
    """Check, paste and confirm on one locked target. Only a cold start can retry a lost paste."""
    reason = _preflight(run, capture, reader, os.environ.get("PANE_SEND_IDLE_ONLY") == "1", interval)
    if reason:
        if emit:
            emit("refused", reason)
        else:
            print(f"pane_send: {reason}; no payload or Enter was sent", file=sys.stderr)
        return 4

    def paste():
        failed = _type_locked(lambda *args: run("send-keys", *args) is not None, wire, limit, gap)
        if failed and limit and emit:
            index, count, sent = failed
            emit("send_miss", "chunk-send-failed", partial=f"{index}/{count}", unsubmitted_bytes=sent)
        return not failed

    if not limit:
        print("pane_send: chunking OFF (PANE_SEND_CHUNK_BYTES=0) -- sends over 1 KB can lose their head on macOS",
              file=sys.stderr)
    if not paste():
        return 1
    time.sleep(settle)

    def recover():
        if _leave_mode(run):
            return True  # Never type into a mode. Continue observing the original paste.
        emit("send_blind_recovered", "resent-after-box-drew", box=box)
        return paste()

    return _finish_locked(run, capture, reader, target, wire.decode(),
                          shown_ticks=shown, interval=interval, box=box, verify=verify,
                          tries=tries, trace=trace, emit=emit,
                          recover=recover if box == "never-drawn" and verify else None)


def _configured_busy(frame):
    return matches_pattern(frame, os.environ.get("KEEPALIVE_BUSY_PATTERNS"))


def _later_veto(run, before, expected):
    """Recheck the whole held delivery before the watchdog spends its one press."""
    frame = pane_state.read_frame(partial(run, "capture-pane", "-p"))
    if frame is None:
        return "capture_failed"
    if _configured_busy(frame):
        return "box_busy"
    verdict, proof = pane_state.later_delivery(frame, before)
    if not proof:
        return "box_" + verdict
    if f"{verdict} {proof}" != expected:
        return "box_changed"
    reason = _leave_mode(run, unattended=True)
    return "unreadable" if reason == "recipient-unreadable" else reason


def _key_locked(tmux, socket, target, key):
    """Press just one key under the caller's recipient lock."""
    return 0 if _run_tmux(tmux, socket or None, target, "send-keys", key) is not None else 1


def _repair_locked(pane, message_id, expect, before, slot):
    """Observe and press at most once while no other sender can change this box."""
    if Path(slot).is_file():
        lease = compaction_lease.read(slot, os.environ["FLEET_NAME"], pane.session)
        if lease.startswith("held "):
            return "compacting", False, None
    frame = pane_state.read_frame(pane.capture)
    if frame is None:
        return "unknown", False, None
    verdict, match = pane_state.held_delivery(frame, message_id, before)
    if not match:
        return verdict, False, None
    if expect and match != expect:
        return "changed", False, match

    reason = _leave_mode(pane.run)
    if reason:
        return {"recipient-copy-mode": "copy-mode", "recipient-mode-not-left": "mode-not-left"}.get(
            reason, "unknown"), False, match
    return verdict, pane.run("send-keys", "Enter") is not None, match


def _control(root: Path, pane: Pane, control: str) -> int:
    """Escape may end the turn a stop awaits. Compact is a new submission."""
    if control not in {"interrupt", "compact"}:
        return 3
    with send_lock(root, pane) as acquired:
        if not acquired:
            return 75
        if control == "interrupt":
            return 0 if pane.run("send-keys", "Escape") is not None else 1
        # A new operator command cannot be an already accepted message.
        os.environ.pop("PANE_SEND_ACCEPTED", None)
        return _send_locked(root, pane, "/compact", ClaudeReader())


def _handoff(root: Path, pane: Pane) -> int:
    """Submit the verbatim Claude command once, only on the frozen private server."""
    command = sys.stdin.buffer.read().decode()
    os.environ.pop("PANE_SEND_ACCEPTED", None)
    with send_lock(root, pane) as admitted:
        if not admitted or not command:
            return 3
        sessions = subprocess.run([pane.tmux, "-L", pane.socket, "list-sessions", "-F", "#{session_name}"],
                                  stdin=subprocess.DEVNULL, capture_output=True)
        if sessions.returncode or sessions.stdout.splitlines() != [pane.session.encode()]:
            return 3
        if pane.run("has-session") is None:
            print("no-session")
            return 0
        # The handoff has no tracked message to repair later. Type once and
        # retry only the Enter while the command is still visible in the box.
        ticks = os.environ.get("PANE_SEND_VERIFY_TICKS", "")
        tries = os.environ.get("PANE_SEND_ENTER_TRIES", "")
        if _send_locked(root, pane, command, ClaudeReader(),
                        verify=int(ticks) if re.fullmatch("[0-9]+", ticks) else 5,
                        tries=int(tries) if re.fullmatch("[0-9]+", tries) else 4):
            return 3
        print("submitted")
        return 0


def _from_shell(operation, tmux, socket, target, *settings):
    """The watchdog already holds the lock across its own checks and records."""
    def emit(kind, reason, **detail):
        if kind == "refused":
            print(kind, reason)
            return
        print(kind, json.dumps(dict(session=target, reason=reason, **detail), separators=(",", ":")), flush=True)

    wire = sys.stdin.buffer.read()
    if operation == "dispatch":
        if not _recipient_exists(tmux, socket, target, emit):
            return 1
        # Startup and watchdog input is literal, even if it inherited a message ID.
        message_id = os.environ.get("PLANE_MSG_ID", "")
        if message_id and not re.fullmatch(r"msg_[0-9a-f]{32}", message_id):
            print("bot_tmux_send: PLANE_MSG_ID is not a minted id -- no plane trailer appended", file=sys.stderr)
            message_id = ""
        payload, digest, length = _wire(wire.decode(errors="surrogateescape"), message_id)
        wire = payload.encode(errors="surrogateescape")
        if digest:
            print("wire", digest, length, flush=True)
    if not wire:
        return 1
    root = Path(os.environ["CLAUDLOBBY_ROOT"])
    what = settings[0] if operation == "press" else "payload"
    lock = (nullcontext(True) if operation == "submit-locked"
            else send_lock(root, Pane(socket, target, tmux), emit=emit, what=what))
    with lock as admitted:
        if not admitted:
            return 75
        if operation == "press":
            return _key_locked(tmux, socket, target, os.fsdecode(wire))
        if _stopping(root, socket):
            emit("refused", "recipient-stopping")
            return 4
        return _script_payload(tmux, socket, target, wire, emit, *settings)


def _script_payload(tmux, socket, target, wire, emit, cap, delay, settle, shown, recovery, verify, tries, interval, trace):
    owner = select.poll()
    owner.register(1, select.POLLERR | select.POLLHUP)

    def run(action, *args):
        # Stop if the caller recording this delivery dies during the send.
        if owner.poll(0):
            raise SystemExit(1)
        return _run_tmux(tmux, socket or None, target, action, *args)

    capture = partial(run, "capture-pane", "-p")
    reader = ClaudeReader(os.environ.get("KEEPALIVE_BUSY_PATTERNS", ""), float(interval))
    # Only startup arms a wait for the first draw. An unreadable pane cannot license a resend.
    ready = os.environ.get("PANE_READY_TICKS", "0")
    box = "unwaited"
    if ready.isascii() and ready.isdecimal() and int(ready):
        box = _wait_box(capture, ready, os.environ["PANE_READY_POLL_S"])
        if box == "never-drawn":
            emit("send_blind", "input-box-never-drawn", box=box)
            shown = recovery
    if trace:
        try:
            Path(trace).mkdir(parents=True, exist_ok=True)
            (Path(trace) / "payload").write_bytes(wire)
        except OSError:
            pass  # Recording cannot decide a send.
    limit = int(cap) if re.fullmatch(r"[0-9]+", cap) else CHUNK_BYTES
    gap = float(delay) if re.fullmatch(r"[0-9]+(?:[.][0-9]*)?|[.][0-9]+", delay) else CHUNK_SETTLE
    return _submit_locked(run, capture, reader, target, wire, limit=limit, gap=gap, settle=float(settle),
                          box=box, shown=int(shown), verify=int(verify), tries=int(tries),
                          interval=float(interval), trace=trace, emit=emit)


def main() -> int:
    if sys.argv[1:] == ["refused"] or (len(sys.argv) == 3 and sys.argv[1] == "later-match"):
        try:
            frame = sys.stdin.buffer.read().decode()
        except UnicodeDecodeError:
            return 2
        # A turn marker can be above the last ten lines used for the tick's summary.
        if _configured_busy(frame):
            return 1
        if sys.argv[1] == "refused":
            return 0 if pane_state.refused_box_empty(frame) else 1
        verdict, proof = pane_state.later_delivery(frame, sys.argv[2])
        print(verdict if proof is None else f"{verdict} {proof}")
        return 1 if proof is None else 0
    if len(sys.argv) == 6 and sys.argv[1] == "key":
        return _key_locked(*sys.argv[2:])
    if len(sys.argv) == 7 and sys.argv[1] == "check-held":
        tmux, socket, target, before, expected = sys.argv[2:]
        veto = _later_veto(partial(_run_tmux, tmux, socket or None, target), before, expected)
        if veto:
            print(veto)
            return 5
        return 0
    if len(sys.argv) >= 5 and sys.argv[1] in ("capture", "busy", "first-use"):
        return _observe(*sys.argv[1:])
    if ((len(sys.argv) == 14 and sys.argv[1] in ("dispatch", "submit", "submit-locked"))
            or (len(sys.argv) == 6 and sys.argv[1] == "press")):
        rc = _from_shell(*sys.argv[1:])
        print("result", rc)
        return rc
    if len(sys.argv) == 7 and sys.argv[1] == "wait-box":
        tmux, socket, target, ticks, interval = sys.argv[2:]
        capture = partial(_run_tmux, tmux, socket or None, target, "capture-pane", "-p")
        print(_wait_box(capture, ticks, interval))
        return 0
    if sys.argv[1:] == ["sanitize"]:
        text = sys.stdin.buffer.read().decode(errors="surrogateescape")
        sys.stdout.buffer.write(sanitize(text).encode(errors="surrogateescape"))
        return 0
    if len(sys.argv) == 6 and sys.argv[1] == "handoff":
        return _handoff(Path(sys.argv[2]), Pane(*sys.argv[3:]))
    if len(sys.argv) == 7 and sys.argv[1] == "control":
        rc = _control(Path(sys.argv[2]), Pane(*sys.argv[3:6]), sys.argv[6])
        if not rc:
            print("control-submitted")
        return rc
    if len(sys.argv) == 8 and sys.argv[1] == "repair":
        pane = Pane(*sys.argv[2:4])
        verdict, pressed, match = "unknown", False, None
        with send_lock(Path(os.environ["CLAUDLOBBY_ROOT"]), pane, repair=True) as admitted:
            if admitted:
                verdict, pressed, match = _repair_locked(pane, *sys.argv[4:])
        print(f"repair-v1\t{verdict}\t{int(pressed)}\t{match or '-'}")
        return 0
    agent_cli, socket, session = sys.argv[1:]
    pane = Pane(socket, session)
    root = Path(os.environ["CLAUDLOBBY_ROOT"])
    message_id = os.environ["PLANE_MSG_ID"]
    if agent_cli == "codex":
        reader = CodexReader(message_id)
    elif agent_cli == "claude":
        reader = ClaudeReader()
    else:
        return 1
    body = sys.stdin.buffer.read().decode()
    print("transport-v1\tinvoked", flush=True)
    digest = length = ""
    if not _recipient_exists(pane.tmux, pane.socket, pane.target):
        rc = 1
    else:
        payload, digest, length = _wire(body, message_id)
        if not payload:
            return 1
        with send_lock(root, pane, required=agent_cli == "codex") as admitted:
            rc = _send_locked(root, pane, payload, reader) if admitted else 75
        if rc == 4:
            digest = length = ""
    print(f"transport-v1\tresult\t{rc}\t{digest}\t{length}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
