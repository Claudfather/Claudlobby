"""Native submissions, explicit targets and honest outcomes on private tmux sockets."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from tempfile import TemporaryDirectory

import pytest

from claudlobby import message_transport as transport, native_session
from claudlobby.standalone import pane_send
from tests.package_fixtures import source_package
from tests.test_native_session import Observation, session_start


MSG = "msg_" + "a" * 32
HASH = "sha256:" + "b" * 64

def test_paste_boundaries_preserve_bytes_and_escape_tmux_separators():
    for wire in (b"x;", b"x;;", b";", b"x\\;", b"mid;string", b"plain"):
        expected = wire[:-1] + b"\\;" if wire.endswith(b";") else wire
        assert list(pane_send._chunks(wire, 0)) == [expected]
    for wire in (b"a" * 3600, (b"L" * 59 + b"\n") * 80):
        chunks = list(pane_send._chunks(wire, 900))
        assert b"".join(chunks) == wire and max(map(len, chunks)) <= 900
        assert all(a != b for a, b in zip(chunks, chunks[1:]))
    assert list(pane_send._chunks(b"aaaa", 1)) == [b"a"] * 4


def test_one_tick_before_rereading_an_unreadable_screen_or_mode(monkeypatch):
    frames = iter([None, None, b""])
    modes = iter([None, b"0 0"])
    waits = []
    monkeypatch.setattr(pane_send.time, "sleep", waits.append)
    assert pane_send._preflight(lambda *_: next(modes), lambda *_: next(frames), pane_send.ClaudeReader(), False) is None
    assert waits == [0.2, 0.2]


def test_typing_only_waits_between_chunks(monkeypatch):
    """One final settle before Enter is separate from the pauses between chunks."""
    waits = []
    monkeypatch.setattr(pane_send.time, "sleep", waits.append)
    monkeypatch.setattr(pane_send, "_run_tmux", lambda *args: b"0 0" if args[3] == "display-message" else b"")
    for size, delay, expected in ((2500, "0.3", [0.3, 0.3]), (2500, "bad", [0.15, 0.15]), (20, "0.3", [])):
        waits.clear()
        rc = pane_send._script_payload("tmux", "sock", "bot", b"x" * size, None, "900", delay, "0.7",
                                   "0", "0", "0", "1", "0.2", "")
        assert rc == 3  # No draw, no Enter
        assert waits == [*expected, 0.7]



@pytest.fixture
def destination(tmp_path):
    root, sockets = tmp_path / "data", tmp_path / "tmux"
    root.mkdir()
    sockets.mkdir()
    return transport.TransportDestination(root, "fleet", "com.test.worker", "worker", sockets)


def test_one_call_preserves_stdin_and_rejects_ambient_shell_and_trace_controls(destination, monkeypatch):
    hostile = {"BASH_ENV": "/tmp/evil", "ENV": "/tmp/evil", "SHELLOPTS": "xtrace",
               "BASH_FUNC_bot_tmux_send%%": "() { exit 0; }", "TMUX_BIN": "/tmp/evil",
               "PATH": "/tmp/evil", "PLANE_MSG_ID": "msg_" + "c" * 32,
               "PLANE_WIRE_OUT": "/tmp/leaked-proof", "PANE_VERIFY_TRACE": "/tmp/leaked-body",
               "PANE_SEND_VERIFY_TICKS": "99", "PANE_SEND_CHUNK_BYTES": "0",
               "TMUX_TMPDIR": "/tmp/foreign-server", "PLANE_EMIT_DISABLED": "0",
               "PANE_SEND_IDLE_ONLY": "1"}
    for key, value in hostile.items():
        monkeypatch.setenv(key, value)
    body = 'quotes "\' $HOME $(touch forbidden) `false` ;\n\t\x1b[31m résumé\n'
    calls = []
    def runner(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t0\t{HASH}\t42\n".encode(), b"")
    result = transport.send(source_package(), destination, message_id=MSG, body=body, runner=runner)
    assert result == transport.TransportOutcome("submitted", HASH, 42, 0)
    assert len(calls) == 1
    command, kwargs = calls[0]
    worker = Path(transport.__file__).with_name("standalone") / "pane_send.py"
    assert command == [sys.executable, "-I", "-S", "-X", "utf8", str(worker),
                       "claude", destination.socket, destination.session]
    assert body not in " ".join(command) and kwargs["input"] == body.encode()
    env = kwargs["env"]
    assert set(env) == {"PATH", "LC_ALL", "CLAUDLOBBY_ROOT", "FLEET_NAME", "TMUX_TMPDIR",
                        "TMPDIR", "PLANE_MSG_ID", "PLANE_EMIT_DISABLED"}
    assert (env["PLANE_MSG_ID"], env["PLANE_EMIT_DISABLED"]) == (MSG, "1")
    assert env["TMUX_TMPDIR"] == env["TMPDIR"] == str(destination.tmux_tmpdir)


def test_a_text_with_no_recorded_message_is_sent_with_an_empty_receipt_id(destination):
    calls = []
    def runner(command, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(command, 0,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t0\t{HASH}\t5\n".encode(), b"")
    result = transport.send(source_package(), destination, message_id=None, body="hello", runner=runner)
    assert result.status == "submitted" and len(calls) == 1
    assert calls[0]["env"]["PLANE_MSG_ID"] == "" and calls[0]["input"] == b"hello"


def test_private_worker_passes_hostile_text_as_data_once(tmp_path):
    # No shell library in the selected resources. Observe what reaches the box.
    native = tmp_path / "native ' quote"
    native.mkdir()
    forbidden = tmp_path / "must-not-exist"
    literal = f'$(touch {shlex.quote(str(forbidden))}) `false` " ;'
    body = literal + "\n\t\x1b[31m résumé\n\n"
    safe = (literal + " résumé").encode()
    with _private_recipient("-literal-") as (_, _, log, destination, package):
        result = transport.send(replace(package, native=native), destination,
                                message_id=MSG, body=body, timeout=5)
        expected = safe + f" ⟦plane:{MSG}⟧\n".encode()
        assert _read_submissions(log, expected) == expected
        assert result == transport.TransportOutcome(
            "submitted", "sha256:" + hashlib.sha256(safe).hexdigest(), len(safe), 0)
    assert not forbidden.exists()


def test_a_stop_refuses_new_input_but_admits_a_message_accepted_before_restart(monkeypatch):
    with _private_recipient("-stop-") as (_, _, log, destination, package):
        request = destination.root / "state" / "stop-requests" / (destination.socket + ".json")
        request.parent.mkdir(parents=True)
        request.write_text('{"waits_for": "step"}')
        refused = transport.send(package, destination, message_id=None, body="new")
        assert refused.status == "failed" and "a stop is on record" in refused.reason
        assert not log.exists()
        monkeypatch.setattr("claudlobby.planned_restart.held_message_ids", lambda root: {MSG})
        result = transport.send(package, destination, message_id=MSG, body="accepted")
        assert result.status == "submitted"
        expected = f"accepted ⟦plane:{MSG}⟧\n".encode()
        assert _read_submissions(log, expected) == expected


@pytest.mark.parametrize("startup_delay", [0, 0.5])
def test_real_native_send_uses_exact_session_and_pane_target(startup_delay):
    tmux = shutil.which("tmux")
    assert tmux, "native transport requires tmux"
    # A short, private socket path stays under macOS's Unix-socket path limit.
    with TemporaryDirectory(prefix="cl-msg-", dir="/tmp") as scratch:
        root = Path(scratch)
        sockets = root / "s"
        home = root / "h"
        sockets.mkdir()
        home.mkdir()
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
               "HOME": str(home), "TMUX_TMPDIR": str(sockets), "TMPDIR": str(sockets)}
        socket = "private-worker"
        def native(*args):
            return subprocess.run([tmux, "-L", socket, "-f", "/dev/null", *args],
                                  env=env, capture_output=True, text=True,
                                  timeout=5, check=True)
        native("new-session", "-d", "-s", "worker-extra", "cat")
        try:
            # The worker draws an input box that shows what is typed: the send
            # presses Enter only once the box shows the payload (#1236), so a
            # bare `cat` pane would correctly never be submitted to.
            box = Path(__file__).resolve().parent / "fixtures" / "input-box-stub.py"
            log = root / "submissions"
            native("new-session", "-d", "-s", "worker",
                   f"sleep {startup_delay}; exec python3 {shlex.quote(str(box))}"
                   f" --log {shlex.quote(str(log))}")
            # new-session returns before the child draws or sets raw mode.
            # Admit the fixture first; its cold start is not transport latency.
            deadline = time.monotonic() + 10
            while True:
                pane = native("capture-pane", "-t", "worker", "-p").stdout
                if any(line.strip() == ">" for line in pane.splitlines()):
                    break
                assert time.monotonic() < deadline, ("fixture did not draw", pane)
                time.sleep(0.02)
            destination = transport.TransportDestination(root, "fleet", socket, "worker", sockets)
            package = replace(source_package(), native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts")
            body = "X" * 1450 + "END_OF_PRIVATE_MESSAGE"
            calls = []
            def runner(command, **kwargs):
                # Both the normal and delayed child must be ready BEFORE the
                # one native call, with no previous input submitted to it.
                ready = native("capture-pane", "-t", "worker", "-p").stdout
                assert any(line.strip() == ">" for line in ready.splitlines()), ready
                assert not log.exists()
                calls.append(command)
                return transport._run(command, **kwargs)
            # The shipped payload observation alone can wait 10 seconds. Keep
            # a bounded outer budget that also covers chunks and native work.
            result = transport.send(package, destination, message_id=MSG, body=body,
                                    timeout=30, runner=runner)
            worker = native("capture-pane", "-t", "worker", "-p", "-S", "-").stdout
            other = native("capture-pane", "-t", "worker-extra", "-p", "-S", "-").stdout
            # Enter submission returns before the receiver necessarily appends
            # its log. Observe a complete line without sending any more input.
            deadline = time.monotonic() + 5
            while True:
                received = log.read_bytes() if log.exists() else b""
                if received.endswith(b"\n"):
                    break
                assert time.monotonic() < deadline, (
                    "receiver log did not complete", result, received, worker, other)
                time.sleep(0.02)
            evidence = (result, received, worker, other)
            assert len(calls) == 1, evidence
            assert result.status == "submitted" and result.native_returncode == 0, evidence
            assert result.wire_sha256 and result.wire_bytes == len(body)
            # The stub normalizes the trailer's LF to a space in its log; one
            # complete line proves one submission of the exact native payload.
            assert received == f"{body} ⟦plane:{MSG}⟧\n".encode(), evidence
            assert "XXXX" in worker and "XXXX" not in other, evidence
        finally:
            subprocess.run([tmux, "-L", socket, "kill-server"], env=env,
                           capture_output=True, timeout=5)


def test_real_native_refuses_existing_input_without_typing_or_enter():
    tmux = shutil.which("tmux")
    assert tmux, "native transport requires tmux"
    with TemporaryDirectory(prefix="cl-held-", dir="/tmp") as scratch:
        root = Path(scratch)
        sockets, home = root / "s", root / "h"
        sockets.mkdir(); home.mkdir()
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
               "HOME": str(home), "TMUX_TMPDIR": str(sockets), "TMPDIR": str(sockets)}
        box = Path(__file__).resolve().parent / "fixtures" / "input-box-stub.py"
        log = root / "submissions"
        command = [tmux, "-L", "private-held", "-f", "/dev/null"]
        def native(*args):
            return subprocess.run([*command, *args], env=env, capture_output=True,
                                  text=True, timeout=5, check=True)
        try:
            native("new-session", "-d", "-s", "worker",
                   f"python3 {shlex.quote(str(box))} --chrome --log {shlex.quote(str(log))}")
            def wait_for(text):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    pane = native("capture-pane", "-t", "worker", "-p").stdout
                    if text in pane:
                        return pane
                    time.sleep(0.02)
                pytest.fail("private input fixture did not render expected text")
            wait_for(">\n")
            original = "STRANDED_PRIVATE_INPUT Esc to cancel"
            native("send-keys", "-t", "worker", "-l", "--", original)
            before = wait_for(original)
            destination = transport.TransportDestination(root, "fleet", "private-held", "worker", sockets)
            package = replace(source_package(), native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts")
            result = transport.send(package, destination, message_id=MSG,
                                    body="NEW_PAYLOAD_MUST_NOT_APPEND", timeout=10)
            assert result.status == "failed" and result.native_returncode is None, result
            assert result.wire_sha256 is result.wire_bytes is None
            assert native("capture-pane", "-t", "worker", "-p").stdout == before
            assert not log.exists()  # No CR submitted either the old or new text.
        finally:
            subprocess.run([*command, "kill-server"], env=env, capture_output=True, timeout=5)


_MENU = "recipient pane showed a menu; nothing was sent"
_FIRST_USE = "recipient waits at one of Claude's first-use screens (see its bot status); nothing was sent"


@pytest.mark.parametrize("screen, reason", [("usage-limit-menu", _MENU), ("credits-first", _MENU),
                                            ("first-use-text-style", _FIRST_USE), ("first-use-security-notes", _FIRST_USE),
                                            ("first-use-trust-folder", _FIRST_USE),
                                            ("first-use-outside-files", _FIRST_USE)])
def test_real_native_types_nothing_into_a_menu(screen, reason):
    """#2325: a worker without Remote Control shows Claude Code's usage-limit
    menu at a limit, and a menu reads typed keys as choices. The body carries a
    digit and the wire a line feed, so the native send refuses before typing:
    not one byte reaches the menu, whichever option is listed first. The screens
    that Claude can open with read an Enter the same way."""
    tmux = shutil.which("tmux")
    assert tmux, "native transport requires tmux"
    fixtures = Path(__file__).resolve().parent / "fixtures"
    with TemporaryDirectory(prefix="cl-menu-", dir="/tmp") as scratch:
        root = Path(scratch)
        sockets, home = root / "s", root / "h"
        sockets.mkdir(); home.mkdir()
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
               "HOME": str(home), "TMUX_TMPDIR": str(sockets), "TMPDIR": str(sockets)}
        credits_first = screen == "credits-first"
        frame = fixtures / "pane-states" / f"{'usage-limit-menu' if credits_first else screen}.txt"
        if credits_first:
            built = (frame.read_text()
                     .replace("❯ 1. Stop and wait for limit to reset", "❯ 1. Switch to usage credits")
                     .replace("  3. Switch to usage credits", "  3. Stop and wait for limit to reset"))
            assert "❯ 1. Switch to usage credits" in built and "3. Stop and wait" in built
            frame = root / "credits-first.txt"
            frame.write_text(built)
        keys = root / "keys"
        stub = fixtures / "menu-pane-stub.py"
        command = [tmux, "-L", "private-menu", "-f", "/dev/null"]
        def native(*args):
            return subprocess.run([*command, *args], env=env, capture_output=True,
                                  text=True, timeout=5, check=True)
        try:
            native("new-session", "-d", "-s", "worker",
                   f"python3 {shlex.quote(str(stub))} {shlex.quote(str(frame))}"
                   f" --keys {shlex.quote(str(keys))}")
            deadline = time.monotonic() + 5
            last = re.findall("[A-Za-z ]{9,}", frame.read_text())[-1]
            while last not in (before := native("capture-pane", "-t", "worker", "-p").stdout):
                if time.monotonic() > deadline:
                    pytest.fail("the frame did not render")
                time.sleep(0.02)
            destination = transport.TransportDestination(root, "fleet", "private-menu", "worker", sockets)
            package = replace(source_package(), native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts")
            result = transport.send(package, destination, message_id=MSG,
                                    body="Reply 3 when the review is done", timeout=20)
            time.sleep(0.5)  # any byte that did cross the pty has reached the record
            assert keys.read_bytes() == b"", "bytes were typed into the menu"
            assert result.status == "failed", result
            assert result.reason == reason
            assert result.wire_sha256 is result.wire_bytes is None
            assert native("capture-pane", "-t", "worker", "-p").stdout == before
        finally:
            subprocess.run([*command, "kill-server"], env=env, capture_output=True, timeout=5)


@pytest.mark.parametrize("marker,reported,actual,expected", [
    (b"pane_send: recipient-input-held; no payload or Enter was sent\n", 4, 4, "failed"),
    (b"unclassified failure", 4, 4, "unknown"),
    (b"pane_send: recipient-input-held; no payload or Enter was sent\n", 4, 1, "unknown"),
    (b"pane_send: recipient-menu-open; no payload or Enter was sent\n", 4, 4, "failed"),
    (b"pane_send: recipient-menu-open; no payload or Enter was sent\n", 4, 1, "unknown"),
    (b"pane_send: recipient-first-use; no payload or Enter was sent\n", 4, 4, "failed"),
    (b"pane_send: recipient-busy; no payload or Enter was sent\n", 4, 4, "failed"),
    (b"pane_send: recipient-busy; no payload or Enter was sent\n", 4, 1, "unknown"),
    (b"pane_send: recipient-unreadable; no payload or Enter was sent\n", 4, 4, "failed"),
    (b"pane_send: recipient-unreadable; no payload or Enter was sent\n", 4, 1, "unknown"),
])
def test_held_refusal_requires_coherent_native_proof(destination, monkeypatch, marker, reported, actual, expected):
    monkeypatch.setattr(transport, "_BOX_HELD_WAIT_S", 0)
    calls = []
    def runner(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, actual,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t{reported}\t{HASH}\t42\n".encode(), marker)
    result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
    assert result.status == expected and len(calls) == 1
    if expected == "failed":
        assert result.wire_sha256 is result.wire_bytes is None


class _Box:
    """The helper's answers to one send after the other, on a clock that only a wait moves."""

    def __init__(self, monkeypatch, *refusals):
        self.refusals, self.tries, self.time = list(refusals), [], 100.0
        monkeypatch.setattr(transport, "_clock", lambda: self.time)
        monkeypatch.setattr(transport, "_sleep", self.sleep)

    def sleep(self, seconds):
        self.time += seconds

    def __call__(self, command, **kwargs):
        self.tries.append(self.time - 100)
        refusal = self.refusals.pop(0) if len(self.refusals) > 1 else self.refusals[0]
        code = 4 if refusal else 0
        return subprocess.CompletedProcess(
            command, code, f"transport-v1\tinvoked\ntransport-v1\tresult\t{code}\t{HASH}\t42\n".encode(),
            f"pane_send: {refusal}; no payload or Enter was sent\n".encode() if refusal else b"")

    def send(self, destination, **options):
        return transport.send(source_package(), destination, message_id=MSG, body="new", runner=self,
                              lease=lambda *a: None, **options)


def test_text_that_leaves_the_box_within_seconds_does_not_refuse_the_send(destination, monkeypatch):
    """Another sender's text stands in the box for a moment after its Enter."""
    box = _Box(monkeypatch, "recipient-input-held", "recipient-input-held", None)
    assert box.send(destination).status == "submitted"
    assert len(box.tries) == 3 and box.tries[-1] <= 3


def test_a_box_that_stays_full_refuses_the_send_after_five_seconds(destination, monkeypatch):
    box = _Box(monkeypatch, "recipient-input-held")
    assert box.send(destination) == transport.TransportOutcome(
        "failed", reason="recipient input already held text; nothing was sent")
    assert box.tries[-1] == 5 and len(box.tries) <= 6


@pytest.mark.parametrize("refusal", ["recipient-menu-open", "recipient-first-use", "recipient-stopping",
                                     "recipient-copy-mode", "recipient-unreadable"])
def test_only_text_in_the_box_is_looked_at_again(destination, monkeypatch, refusal):
    box = _Box(monkeypatch, refusal, None)
    assert box.send(destination).status == "failed" and box.tries == [0]


def test_what_the_second_look_finds_is_the_answer(destination, monkeypatch):
    box = _Box(monkeypatch, "recipient-input-held", "recipient-stopping", None)
    assert "a stop is on record" in box.send(destination).reason and len(box.tries) == 2


def test_only_an_idle_only_send_asks_the_native_helper_to_refuse_a_running_turn(destination):
    seen = []
    def runner(command, **kwargs):
        seen.append(kwargs["env"])
        return subprocess.CompletedProcess(command, 0,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t0\t{HASH}\t42\n".encode(), b"")
    for idle_only in (False, True):
        transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner,
                       idle_only=idle_only)
    plain, idle = seen
    assert "PANE_SEND_IDLE_ONLY" not in plain
    assert idle == {**plain, "PANE_SEND_IDLE_ONLY": "1", "PANE_SEND_LOCK_WAIT_S": "5"}


@pytest.mark.parametrize(("marker", "reason"), [
    (b"pane_send: recipient-busy; no payload or Enter was sent\n", "recipient pane was busy; nothing was sent"),
    (b"pane_send: recipient-unreadable; no payload or Enter was sent\n",
     "recipient pane could not be read; nothing was sent"),
])
def test_an_idle_only_refusal_gives_the_reason_of_the_senders_own_look(destination, marker, reason):
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 4,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t4\t{HASH}\t42\n".encode(), marker)
    result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner,
                            idle_only=True)
    assert (result.status, result.reason) == ("failed", reason)
    assert result.wire_sha256 is result.wire_bytes is None


@pytest.mark.parametrize(("field", "value"), [("socket", "../foreign"), ("socket", ""),
                                                ("session", "worker:0"), ("session", "*")])
def test_nonliteral_targets_refuse_before_launch(destination, field, value):
    with pytest.raises(ValueError, match="literal"):
        replace(destination, **{field: value})


def test_prelaunch_refusal_differs_from_partial_and_timeout_uncertainty(destination):
    package = source_package()
    def must_not_run(*args, **kwargs):
        pytest.fail("invalid input reached the native runner")
    for message_id, body in ((MSG + "\n", "hi"), ("", "hi"), (MSG, "has\0null")):
        with pytest.raises(ValueError):
            transport.send(package, destination, message_id=message_id, body=body, runner=must_not_run)
    missing = transport.send(replace(package, native=destination.root / "missing"), destination,
                             message_id=MSG, body="hi", runner=must_not_run)
    assert missing.status == "failed"
    def failed_launch(*args, **kwargs):
        raise OSError("not executable")
    assert transport.send(package, destination, message_id=MSG, body="hi", runner=failed_launch).status == "failed"
    calls = []
    def partial(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t1\t{HASH}\t42\n".encode(), b"partial chunk")
    result = transport.send(package, destination, message_id=MSG, body="hi", runner=partial)
    assert result.status == "unknown" and result.wire_sha256 == HASH
    assert len(calls) == 1  # A failed chunk never causes a second payload send.
    def no_session(command, **kwargs):
        return subprocess.CompletedProcess(command, 1,
            b"transport-v1\tinvoked\ntransport-v1\tresult\t1\t\t\n",
            b"bot_tmux_send: session 'worker' not found on socket 'private'"
            b" - send dropped (logged)\n")
    missing_session = transport.send(package, destination, message_id=MSG, body="hi",
                                     runner=no_session)
    assert missing_session.status == "failed" and missing_session.wire_sha256 is None
    assert missing_session.native_returncode is None
    def timed_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=b"transport-v1\tinvoked\n")
    result = transport.send(package, destination, message_id=MSG, body="hi", runner=timed_out)
    assert result.status == "unknown" and result.wire_sha256 is result.wire_bytes is None


def test_timeout_kills_only_owned_group_with_a_bounded_cleanup(destination, monkeypatch):
    class Process:
        pid = 912345
        stdin, stdout, stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()
        def communicate(self, **kwargs):
            waits.append(kwargs)
            raise subprocess.TimeoutExpired("native", kwargs["timeout"], output=b"transport-v1\tinvoked\n")
        def wait(self, *, timeout):
            assert timeout == 1
    waits, kills = [], []
    process = Process()
    def popen(command, **kwargs):
        assert kwargs["start_new_session"] is True and kwargs["stdin"] == subprocess.PIPE
        return process
    monkeypatch.setattr(transport.subprocess, "Popen", popen)
    monkeypatch.setattr(transport.os, "killpg", lambda pid, sig: kills.append((pid, sig)))
    # No compaction lease (#1053 PR 6): the lease read is a process of its own,
    # and this test is about the native call's.
    result = transport.send(source_package(), destination, message_id=MSG, body="hi", timeout=2,
                            lease=lambda package, destination: None)
    assert result.status == "unknown"
    assert kills == [(process.pid, signal.SIGTERM), (process.pid, signal.SIGKILL)]
    assert waits == [{"input": b"hi", "timeout": 2}, {"timeout": 1}, {"timeout": 1}]
    assert all(stream.closed for stream in (process.stdin, process.stdout, process.stderr))


def test_timeout_allows_shell_exit_cleanup(tmp_path):
    temporary = tmp_path / "credential-config"
    command = ["/bin/bash", "--noprofile", "--norc", "-c",
               'trap \'rm -f -- "$1"\' EXIT; : > "$1"; sleep 30', "_", str(temporary)]
    with pytest.raises(subprocess.TimeoutExpired):
        transport._run(command, input=b"", env={"PATH": "/usr/bin:/bin"}, timeout=0.5)
    assert not temporary.exists()


# A real tmux server on a private socket, with the input-box stand-in as the recipient.
@contextmanager
def _private_recipient(prefix):
    tmux = shutil.which("tmux")
    assert tmux, "native transport requires tmux"
    with TemporaryDirectory(prefix=prefix, dir="/tmp") as scratch:
        root = Path(scratch)
        sockets, home = root / "s", root / "h"
        sockets.mkdir(); home.mkdir()
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
               "HOME": str(home), "TMUX_TMPDIR": str(sockets), "TMPDIR": str(sockets)}
        socket = "private-" + prefix.strip("-")
        box = Path(__file__).resolve().parent / "fixtures" / "input-box-stub.py"
        log = root / "submissions"
        def native(*args):
            return subprocess.run([tmux, "-L", socket, "-f", "/dev/null", *args],
                                  env=env, capture_output=True, text=True, timeout=5, check=True)
        try:
            native("new-session", "-d", "-s", "worker",
                   f"python3 {shlex.quote(str(box))} "
                   f"--log {shlex.quote(str(log))}")
            native("set-option", "-g", "mode-keys", "emacs")
            native("set-option", "-g", "mouse", "off")
            def wait_for(text):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    pane = native("capture-pane", "-t", "worker", "-p").stdout
                    if text in pane:
                        return pane
                    time.sleep(0.02)
                pytest.fail("private input fixture did not render expected text")
            wait_for(">")
            destination = transport.TransportDestination(root, "fleet", socket, "worker", sockets)
            package = replace(source_package(),
                              native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts")
            yield native, wait_for, log, destination, package
        finally:
            subprocess.run([tmux, "-L", socket, "kill-server"], env=env, capture_output=True, timeout=5)


# #3301: a pane in tmux copy mode gives every key to the copy-mode key table, not
# to the program in it, so a send typed into one is lost.
def _enter_copy_mode(native):
    native("copy-mode", "-t", "worker")
    mode = native("display-message", "-p", "-t", "worker", "#{pane_in_mode} #{session_attached}").stdout
    assert mode.split() == ["1", "0"], mode


def _read_submissions(log, expected=None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        received = log.read_bytes() if log.exists() else b""
        if received == expected or (expected is None and received.endswith(b"\n")):
            return received
        time.sleep(0.02)
    return log.read_bytes() if log.exists() else b""


def test_receiver_records_deliberately_interleaved_chunks():
    """#2036. Only mixed bytes count as interleaving, never a refused send."""
    with _private_recipient("-mixed-") as (native, _, log, _, _):
        chunks = ("A" * 300, "B" * 300, "A" * 300)
        for chunk in chunks:
            native("send-keys", "-t", "worker", "-l", "--", chunk)
        native("send-keys", "-t", "worker", "Enter")
        mixed = ("".join(chunks) + "\n").encode()
        assert _read_submissions(log, mixed) == mixed


@pytest.mark.parametrize("shared", [False, True], ids=["independent-locks", "shared-lock"])
def test_overlapping_chunked_sends_to_one_pane(shared):
    """#2036. A second sender either sees held input or waits for the shared lock."""
    a, b = ("".join(f"{letter}{i:04d} " for i in range(1, 301)) for letter in "AB")
    other = "msg_" + "b" * 32

    with _private_recipient("-pair-") as (native, wait_for, log, destination, package):
        native("resize-window", "-t", "worker", "-x", "250", "-y", "60")

        def runner(command, *, env, **kwargs):
            if env["PLANE_MSG_ID"] == MSG:
                if not shared:
                    # This one-shot hook holds A after its first chunk until
                    # B has checked the input box.
                    native("set-hook", "-g", "after-send-keys",
                           "set-hook -gu after-send-keys ; wait-for b-finished")
            else:
                # Launch B once the box shows A's first chunk, before its last.
                assert "A0300" not in wait_for("A0001")
                if not shared:
                    # Keep the same server and give the negative control its own lock root.
                    env["CLAUDLOBBY_ROOT"] = str(destination.root / "different-lock")
            return transport._run(command, env=env, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(transport.send, package, destination, message_id=MSG,
                                body=a, timeout=30, runner=runner)
            try:
                second = transport.send(package, destination, message_id=other,
                                        body=b, timeout=30, runner=runner)
            finally:
                if not shared:
                    native("wait-for", "-S", "b-finished")
        assert first.result().status == "submitted", first.result()
        expected = f"{a} ⟦plane:{MSG}⟧\n".encode()
        if shared:
            assert second.status == "submitted", second
            expected += f"{b} ⟦plane:{other}⟧\n".encode()
        else:
            assert second == transport.TransportOutcome(
                "failed", reason="recipient input already held text; nothing was sent")
        assert _read_submissions(log, expected) == expected


def _start_folder(destination):
    bot = destination.root / destination.session  # start-bot.sh names the session after the folder
    (bot / "data").mkdir(parents=True)
    (bot / ".claude").mkdir()
    (bot / ".claude/session.md").touch()
    (bot / "bot.conf").touch()
    return bot


def _start(destination, package, log, after, **env):
    """start-bot.sh itself, from the line after the one that begins with *after* to its idle mark.
    The wait for Telegram is a stand-in, and the input box plays Claude Code."""
    script = (package.native / "start-bot.sh").read_text(encoding="utf-8")
    script = script[script.index("\n", script.index(after) + 1):script.index("# Mark bot as idle")]
    root, bot = destination.root, destination.root / destination.session
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": str(root / "h"),
           "TMUX_TMPDIR": str(destination.tmux_tmpdir), "CLAUDLOBBY_ROOT": str(root), "BOT_DIR": str(bot),
           "BOT_LABEL": "worker", "TMUX_SOCKET": destination.socket, "TMUX_SESSION": destination.session,
           "PLANE_EMIT_DISABLED": "1", "SESSION_RESUME_COMMAND": "/resume-it", "STARTUP_PROMPT": "Begin.",
           "CLAUDE_BIN": str(Path(__file__).resolve().parent / "fixtures/input-box-stub.py"),
           "CLAUDE_FLAGS": f"--log {shlex.quote(str(log))}",
           "_provider": "claude", "_sb_plugin_startup_policy": "manage", "_start_cause": "test", **env}
    telegram = 'wait_bridge_ready_state() { until [ -e "$BOT_DIR/up" ]; do sleep 0.05; done; printf up; }\n'
    with (root / "out").open("wb") as out:
        return subprocess.Popen(["/bin/bash", "-c", '. "$0"; set -euo pipefail\n' + telegram + script,
                                 str(package.native / "lib-common.sh")],
                                env=env, stdout=out, stderr=out, start_new_session=True)


def _end(start):
    if start.poll() is None:
        os.killpg(start.pid, signal.SIGKILL)  # the subshell that waits for Telegram, too
        start.wait()


@pytest.mark.parametrize(("mode", "expected"), [("fresh", ["/resume-it", "set +H; Begin.", "a task"]),
                                                ("resume", ["a task"])])
def test_a_message_sent_while_a_start_waits_for_telegram_goes_in_after_the_starts_own_input(
        monkeypatch, mode, expected):
    """Runs start-bot.sh from the end of the old session on (_start): it spawns the new
    session, waits, then types what only a fresh session gets."""
    with _private_recipient("-start-") as (_, wait_for, log, destination, package):
        root, bot = destination.root, _start_folder(destination)
        start = _start(destination, package, log, "# Keep the shared start marker", _native_mode=mode, _native_session_id="")
        waits = threading.Event()
        monkeypatch.setattr(transport, "_sleep", lambda seconds: (waits.set(), time.sleep(0.02)))

        def until(ready):
            deadline = time.monotonic() + 30
            while not ready():
                assert start.poll() is None and time.monotonic() < deadline, (root / "out").read_text()
                time.sleep(0.02)

        try:
            until((bot / "data/.spawn").exists)
            wait_for(">")
            with ThreadPoolExecutor(max_workers=1) as pool:
                sent = pool.submit(transport.send, package, destination, message_id=None, body="a task")
                until(lambda: waits.is_set() or sent.done())
                (bot / "up").touch()
            assert sent.result().status == "submitted", sent.result()
            assert start.wait(timeout=60) == 0, (root / "out").read_text()
        finally:
            _end(start)
        received = _read_submissions(log, "".join(f"{line}\n" for line in expected).encode())
        assert received.decode().splitlines() == expected
        assert waits.is_set() is (mode == "fresh")
        assert not list((root / "state/pane-send").glob("*.starting"))


# The launch door of the claudlobby command, for a made-up account. Every other call gets no answer.
LAUNCH_DOOR = """#!{python}
import sys
sys.path.insert(0, {repo!r})
from pathlib import Path
from types import SimpleNamespace
from claudlobby import native_session as native
from claudlobby.standalone import resources
if sys.argv[3:5] == ["_native-session", "launch"]:
    resources.get_resources = lambda: None
    native._context = lambda *_: (None, Path({account!r}))
    native.require_provider = lambda _: None
    sys.exit(native.entry(SimpleNamespace(action="launch", root=sys.argv[2], directory=sys.argv[5],
                                          label=sys.argv[6], tmpdir=sys.argv[7])))
"""


@pytest.mark.parametrize(("went_in", "typed", "says"), [
    (False, ["/resume-it", "set +H; Begin."], "this one begins a session and gives it its first input"),
    (True, [], "this one continues that session, and its startup prompt may be missing"),
], ids=["nothing-went-in", "something-went-in"])
def test_the_start_after_one_that_was_cut_off_gives_the_first_input_once(went_in, typed, says):
    """The first start ends after Claude Code came up and before it typed anything. The next one
    types the resume command and the startup prompt, unless the session was given something."""
    with _private_recipient("-cut-") as (_, wait_for, log, destination, package):
        destination = replace(destination, root=destination.root.resolve())  # macOS: /tmp is a link
        root, bot = destination.root, _start_folder(destination)
        account, door = root / "account", root / "claudlobby"
        door.write_text(LAUNCH_DOOR.format(python=sys.executable, account=str(account),
                                           repo=str(Path(__file__).resolve().parents[1])))
        door.chmod(0o755)

        def begin():
            return _start(destination, package, log, "# Resolve only the retained native identity",
                          CLAUDLOBBY_CLI=str(door), BOT_ID="worker")

        first = begin()
        try:
            deadline = time.monotonic() + 30
            while not (bot / "data/.spawn").exists():
                assert first.poll() is None and time.monotonic() < deadline, (root / "out").read_text()
                time.sleep(0.02)
            wait_for(">")
            cut = native_session.read(bot)
            native_session.capture(bot, destination.socket, destination.tmux_tmpdir, account, Observation(root),
                                   session_start(bot, account, cut["session_id"]), caller=os.getpid())
        finally:
            _end(first)
        assert not log.exists() and list((root / "state/pane-send").glob("*.starting"))
        if went_in:
            Path(cut["transcript"]).parent.mkdir(parents=True)
            Path(cut["transcript"]).write_text("{}\n")
        (bot / "up").touch()
        second = begin()
        try:
            assert second.wait(timeout=60) == 0, (root / "out").read_text()
        finally:
            _end(second)
        assert _read_submissions(log, "".join(f"{line}\n" for line in typed).encode()).decode().splitlines() == typed
        assert (native_session.read(bot)["session_id"] == cut["session_id"]) is went_in
        assert [line.split(" ", 1)[1] for line in (bot / "logs/startup.log").read_text().splitlines()
                if says in line] and not list((root / "state/pane-send").glob("*.starting"))


@pytest.mark.parametrize("cli", ["claude", "codex"])
@pytest.mark.parametrize(("alive", "minutes", "sends", "ends"),
                         [(True, 0, 0, 60.0), (True, 61, 1, 10.0), (False, 0, 1, 10.0)],
                         ids=["still-starting", "a-mark-of-over-an-hour", "a-start-that-died"])
def test_a_start_holds_a_message_back_until_60_s_after_the_send_began(
        destination, monkeypatch, alive, minutes, sends, ends, cli):
    """A compaction that took 10 of those seconds counts in. A mark of over an hour is from a start that was cut
    off, whoever has its process ID now."""
    died = subprocess.Popen(["true"])
    died.wait()
    marker = destination.root / "state/pane-send/com.test.worker--worker.starting"
    marker.parent.mkdir(parents=True)
    marker.write_text(f"{os.getpid() if alive else died.pid}\n")
    written = time.time() - minutes * 60
    os.utime(marker, (written, written))
    now, calls, leases = [0.0], [], iter([1.0] * 10)
    monkeypatch.setattr(transport, "_clock", lambda: now[0])
    monkeypatch.setattr(transport, "_sleep", lambda seconds: now.append(now.pop() + seconds))

    def runner(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, b"", b"")

    outcome = transport.send(source_package(), replace(destination, agent_cli=cli),
                             message_id=MSG if cli == "codex" else None, body="a task",
                             runner=runner, lease=lambda *_: next(leases, None))
    if calls:
        assert calls[0][-3:] == [cli, destination.socket, destination.session]
    assert (len(calls), now) == (sends, [ends])
    if not sends:
        assert outcome == transport.TransportOutcome("failed", reason=transport.SESSION_ABSENT)


@pytest.mark.parametrize("body", ["a whole message typed into a pane in copy mode",
                                  "quit queue q: a first chunk that holds a q"])
def test_real_native_send_into_a_pane_in_copy_mode_is_submitted_whole(body):
    """R1 and R2: no client is attached, so the send leaves copy mode first and
    the stand-in records the whole payload. A `q` in the first chunk would have
    left copy mode itself, one key into the text."""
    with _private_recipient("-cm1-") as (native, wait_for, log, destination, package):
        _enter_copy_mode(native)
        result = transport.send(package, destination, message_id=MSG, body=body, timeout=30)
        received = _read_submissions(log, f"{body} ⟦plane:{MSG}⟧\n".encode())
        assert received == f"{body} ⟦plane:{MSG}⟧\n".encode(), (result, received)
        assert result.status == "submitted", result


def test_real_native_repair_enter_reaches_a_box_whose_pane_entered_copy_mode():
    """R3: the payload was typed and left unsubmitted, then the pane went into
    copy mode. The repair's one Enter would go to the copy-mode key table; it
    leaves copy mode first, so the stand-in records the submit."""
    with _private_recipient("-cm3-") as (native, wait_for, log, destination, package):
        wire = f"[Claudlobby message] note ⟦plane:{MSG}⟧"
        native("send-keys", "-t", "worker", "-l", "--", wire)
        wait_for(wire)
        _enter_copy_mode(native)
        outcome = transport.press_held_enter(package, destination, message_id=MSG, before="empty")
        received = _read_submissions(log, (wire + "\n").encode())
        assert received == (wire + "\n").encode(), (outcome, received)
        assert (outcome.verdict, outcome.pressed) == ("text", True), outcome


@pytest.mark.parametrize(("marker", "reason"), [
    (b"pane_send: recipient-copy-mode; no payload or Enter was sent\n",
     "recipient pane was in tmux copy mode with a client attached; nothing was sent"),
    (b"pane_send: recipient-mode-not-left; no payload or Enter was sent\n",
     "recipient pane stayed in a tmux mode after a cancel; nothing was sent"),
])
def test_a_tmux_mode_refusal_is_a_definite_failure_with_its_reason(destination, marker, reason):
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 4,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t4\t{HASH}\t42\n".encode(), marker)
    result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
    assert (result.status, result.reason) == ("failed", reason)
    assert result.wire_sha256 is result.wire_bytes is None


@pytest.mark.parametrize(("reason", "named"), [
    ("recipient-copy-mode", "entered tmux copy mode with a client attached"),
    ("recipient-mode-not-left", "stayed in a tmux mode after a cancel"),
    ("recipient-unreadable", "could not be read"),
])
def test_an_enter_not_pressed_stays_unknown_and_names_what_the_pane_did(destination, reason, named):
    marker = f"pane_send: {reason}; payload typed, Enter not pressed\n".encode()
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 3,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t3\t{HASH}\t42\n".encode(), marker)
    result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
    assert (result.status, result.wire_sha256, result.native_returncode) == ("unknown", HASH, 3)
    assert named in result.reason and result.reason.endswith("Enter not pressed")


def test_an_enter_withheld_on_an_unshown_text_says_where_the_text_is(destination, capsys):
    assert pane_send._finish_locked(pytest.fail, lambda *_: b"", pane_send.ClaudeReader(),
                                    "worker", "new", shown_ticks=1) == 3
    line = capsys.readouterr().err.encode()

    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 3,
            f"transport-v1\tinvoked\ntransport-v1\tresult\t3\t{HASH}\t42\n".encode(), line)
    result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
    assert (result.status, result.wire_sha256, result.native_returncode) == ("unknown", HASH, 3)
    assert result.reason == ("the end of the text was never seen in the recipient's input box, so Enter was "
                             "not pressed; the text may sit there unsent")


def test_a_send_whose_end_nobody_could_read_is_not_called_submitted(destination, capsys):
    frames = iter([b"> new", None, None])  # Both styled and plain reads fail after Enter.
    assert pane_send._finish_locked(lambda *_: b"0 0", lambda *_: next(frames), pane_send.ClaudeReader(),
                                    "worker", "new", verify=1, interval=0) == 0

    def send(line):
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 0,
                f"transport-v1\tinvoked\ntransport-v1\tresult\t0\t{HASH}\t42\n".encode(), line)
        return transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
    result = send(capsys.readouterr().err.encode())
    assert (result.status, result.wire_sha256, result.native_returncode) == ("unknown", HASH, 0)
    assert result.reason == ("recipient pane could not be read after Enter was pressed; "
                             "whether it took the text is not known")
    assert send(b"").status == "submitted"


def test_the_enter_not_pressed_line_needs_rc_3_and_an_unclassified_rc_3_is_unchanged(destination):
    marker = b"pane_send: recipient-copy-mode; payload typed, Enter not pressed\n"
    for actual, line in ((1, marker), (3, b"unclassified failure")):
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, actual,
                f"transport-v1\tinvoked\ntransport-v1\tresult\t3\t{HASH}\t42\n".encode(), line)
        result = transport.send(source_package(), destination, message_id=MSG, body="new", runner=runner)
        assert result.status == "unknown"
        assert result.reason == "native submission did not complete with a valid success result"


@pytest.mark.parametrize(("verdict", "reason"), [
    ("copy-mode", "pane was in tmux copy mode with a client attached; no Enter pressed"),
    ("mode-not-left", "pane stayed in a tmux mode after a cancel; no Enter pressed"),
])
def test_the_repair_names_a_pane_in_a_tmux_mode_and_presses_nothing(destination, verdict, reason):
    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, f"repair-v1\t{verdict}\t0\ttext\n".encode(), b"")
    outcome = transport.press_held_enter(source_package(), destination, message_id=MSG, runner=runner)
    assert outcome == transport.EnterRepairOutcome(verdict, False, "text", reason)
