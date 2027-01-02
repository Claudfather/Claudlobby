"""Terminal classification and delivery constraints independent of any sign-in."""

from dataclasses import replace
import fcntl
import io
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from claudlobby import message_context, message_transport, request_receipts
from claudlobby.assignment_delivery import deliver
from claudlobby.message_payload import MessageBody
from claudlobby.paths import Paths
from claudlobby.standalone import codex_pane, pane_send
from tests.conftest import constructed_env
from tests.package_fixtures import git_package
from tests.test_message_operations import _manager_delivery, estate  # noqa: F401

RULE = "─" * 80
HINT = "\033[2mAsk Codex to do anything\033[0m"
ID = "msg_" + "a" * 32


def _screen(body=HINT, *, status="", footer="  ? for shortcuts"):
    return f"{status}\n{RULE}\n› {body}\n{RULE}\n  example default · work\n{footer}\n"


@pytest.mark.parametrize("screen,expected", [
    (_screen(), "empty"),
    (_screen("Ask Codex to do anything"), "held"),
    (_screen("typed by a person"), "held"),
    (_screen("Ask Codex to do anything", footer=""), "held"),
    (_screen(HINT + "\n  unfinished draft"), "held"),
    (_screen(status="• Working (2s • esc to interrupt)"), "busy"),
    (_screen(status="  Resuming session…"), "unknown"),
    (_screen(footer="  enter confirm · esc back"), "unknown"),
    ("Trust this folder?\n› 1. Trust and continue", "unknown"),
    ("Hooks need review\n› 1. Review hooks", "unknown"),
    ("", "unknown"),
])
def test_only_an_idle_styled_prompt_is_empty(screen, expected):
    assert codex_pane.classify(screen) == expected


def test_enter_requires_own_marker_inside_the_current_input():
    body = f"payload\n  ⟦plane:{ID}⟧"
    assert codex_pane.classify(_screen(body, footer=""), ID) == "shown"
    for screen in (_screen(status=body), _screen(body + "extra"),
                   _screen(body, status="• Working (3s • esc to interrupt)"),
                   _screen(body.replace("aaa", "bbb")), _screen("payload")):
        assert codex_pane.classify(screen, ID) != "shown"


@pytest.mark.parametrize("manager", ["claude", "codex"])
@pytest.mark.parametrize("worker", ["claude", "codex"])
def test_runtime_is_frozen_while_delivery_stays_tmux(estate, manager, worker):  # noqa: F811
    ctx, route, package, conn, _, assignment = _manager_delivery(estate)
    fleet = route.selected.fleet
    fleet.bots["manager"].agent_cli = manager
    fleet.bots["worker"].agent_cli = worker
    selection = replace(route.selected, paths=Paths(root=ctx.root, package=git_package(ctx.root)))
    route = replace(route, peer_destination=message_context._transport(selection, "worker"),
                    manager_destination=message_context._transport(selection, "manager"))
    seen = []

    def send(package, destination, **kwargs):
        seen.append(destination.agent_cli)
        return message_transport.TransportOutcome("submitted", "sha256:" + "a" * 64, 50, 0)

    body = MessageBody("Review the sample")
    rid = str(uuid4())
    first = deliver(ctx, route, package, rid, assignment.assignment_id, body, transport=send)
    assert first.delivery == "submitted"
    binding = route.receipt_binding()
    assert binding.peer_destination.agent_cli == worker
    assert binding.manager_destination.agent_cli == manager
    assert deliver(ctx, route, package, rid, assignment.assignment_id, body, transport=send).replayed
    assert [row[0] for row in conn.execute("SELECT carrier FROM events WHERE kind='transmission'")] == ["tmux"]
    other = "claude" if worker == "codex" else "codex"
    updated = replace(route, peer_destination=replace(route.peer_destination, agent_cli=other))
    assert not request_receipts.same_native_route(route.receipt_binding(), updated.receipt_binding())
    with pytest.raises(request_receipts.ReceiptConflict):
        deliver(ctx, updated, package, rid, assignment.assignment_id, body, transport=send)
    assert seen == [worker]


def test_codex_never_repairs_using_claude_paste_chips(estate):  # noqa: F811
    route, package, _ = estate
    dest = replace(route.peer_destination, agent_cli="codex")

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected terminal I/O")

    repair = message_transport.press_held_enter(package, dest, message_id=ID, runner=unexpected)
    assert not repair.pressed
    missing = message_transport.send(package, dest, message_id=None, body="example", runner=unexpected)
    assert missing.status == "failed" and missing.wire_bytes is None
    with pytest.raises(ValueError, match="unknown recipient CLI"):
        replace(dest, agent_cli="unsupported")


@pytest.mark.parametrize("frame,box,place", [
    (_screen().encode(), "empty", "empty"),
    (_screen("pending").encode(), "held", "held"),
    (_screen(status="esc to interrupt").encode(), "busy", "unknown"),
    (b"Trust this folder?", "unknown", "unknown"),
    (b"\xff", "unknown", "unknown"),
])
def test_codex_look_reads_only_the_styled_frozen_target(estate, frame, box, place):  # noqa: F811
    route, package, _ = estate
    dest = replace(route.peer_destination, agent_cli="codex")

    def capture(command, **kwargs):
        assert command == ["tmux", "-L", dest.socket, "capture-pane", "-t", f"={dest.session}:", "-p", "-e"]
        return subprocess.CompletedProcess(command, 0, frame, b"")

    assert message_transport.read_box(package, dest, busy=True, runner=capture) == box
    assert message_transport.place_for_a_message(package, dest, runner=capture) == place
    assert message_transport.at_rest(package, dest, runner=capture) is (box == "empty")


@pytest.mark.parametrize("case,status,keys", [
    ("stop", "failed", []), ("no-lock", "unknown", []),
    ("held", "failed", []), ("busy", "failed", []), ("unreadable", "failed", []),
    ("other-id", "unknown", ["-l"]), ("lost", "unknown", ["-l"]),
    ("ok", "submitted", ["-l", "Enter"]),
])
def test_codex_submission_checks_the_box_and_own_marker_under_one_lock(
        estate, monkeypatch, capsysbinary, case, status, keys):  # noqa: F811
    route, package, _ = estate
    dest = replace(route.peer_destination, agent_cli="codex")
    lock = dest.root / "state/pane-send" / f"{dest.socket}--{dest.session}.lock"
    if case == "stop":
        request = dest.root / "state/stop-requests" / f"{dest.socket}.json"
        request.parent.mkdir(parents=True, exist_ok=True)
        request.write_text("{}")
    if case == "no-lock":
        lock.mkdir(parents=True)
    typed = []

    def run(tmux, socket, target, action, *args):
        assert (tmux, socket, target) == ("tmux", dest.socket, f"={dest.session}:")
        if action == "has-session":
            return b""
        assert case not in ("stop", "no-lock")
        with lock.open() as check, pytest.raises(BlockingIOError):
            fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "capture-pane":
            assert args == ("-p", "-e")
            if typed:
                if case == "lost":
                    return None
                marker = ID.replace("aaa", "bbb") if case == "other-id" else ID
                return _screen(f"message\n  ⟦plane:{marker}⟧", footer="").encode()
            return {"held": _screen("draft").encode(), "busy": _screen(status="esc to interrupt").encode(),
                    "unreadable": None}.get(case, _screen().encode())
        if action == "display-message":
            return b"0 0"
        assert action == "send-keys"
        if args[0] == "-l":
            assert args[2] == f"message\n⟦plane:{ID}⟧".encode()
        typed.append(args[0])
        return b""

    def worker(command, *, input, env, timeout):
        assert env["PANE_SEND_IDLE_ONLY"] == "1"
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", command[5:])
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(input)))
            patch.setattr(os, "environ", env)
            patch.setattr(pane_send, "_run_tmux", run)
            patch.setattr(pane_send.time, "sleep", lambda delay: None)
            rc = pane_send.main()
        return subprocess.CompletedProcess(command, rc, *capsysbinary.readouterr())

    result = message_transport.send(package, dest, message_id=ID, body="message", runner=worker,
                                    lease=lambda *_: None)
    assert (result.status, typed) == (status, keys)
    if typed:
        assert result.wire_bytes == len("message")


@pytest.mark.parametrize("after_busy", ["empty", "unknown", "busy", "racing"])
def test_codex_report_waits_before_its_only_submission(estate, monkeypatch, after_busy):  # noqa: F811
    route, package, _ = estate
    dest = replace(route.manager_destination, agent_cli="codex")
    now = [0.0]
    sent = []
    monkeypatch.setattr(message_transport, "_clock", lambda: now[0])
    monkeypatch.setattr(message_transport, "_sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def read(package, target, *, busy, **kwargs):
        assert target == dest and busy
        if now[0] < 4 or after_busy == "busy":
            return "busy"
        return "unknown" if after_busy == "unknown" else "empty"

    def submit(target, payload, env, **kwargs):
        assert target == dest and env["PANE_SEND_IDLE_ONLY"] == "1"
        sent.append((now[0], env["PLANE_MSG_ID"]))
        # Another turn may start between our last read and the locked check.
        if after_busy == "racing":
            return message_transport.TransportOutcome("failed", reason=message_transport.NOT_IDLE["busy"])
        return message_transport.TransportOutcome("submitted")

    monkeypatch.setattr(message_transport, "read_box", read)
    monkeypatch.setattr(message_transport, "_submit", submit)
    result = message_transport.send(package, dest, message_id=ID, body="Finished",
                                    wait_for_turn=True, repeatable=True, lease=lambda *_: None)
    assert sent == ([(4, ID)] if after_busy in ("empty", "racing") else [])
    assert result.status == ("submitted" if after_busy == "empty" else "failed")
    if after_busy == "busy":
        assert now[0] == message_transport._COMPACTION_WAIT_S


@pytest.mark.parametrize("mode", ["fresh", "resume"])
@pytest.mark.parametrize("blocked", [False, True])
def test_codex_holds_the_sender_until_native_confirmation(tmp_path, mode, blocked):
    native = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts"
    source = (native / "start-bot.sh").read_text()
    # Exercise the shared spawn path with an isolated confirmation, no real service.
    fragment = source[source.index("_starting="):source.index("# Mark bot as idle")]
    marker = tmp_path / "state/pane-send/com.example.worker--worker.starting"
    marker.parent.mkdir(parents=True)
    if blocked:
        marker.mkdir()
    script = """
        . "$1/lib-common.sh"
        set -euo pipefail
        bot_tmux() {
            if [ "$2" = resize-window ]; then
                check_marker "$*" "$MARKER"
            fi
        }
        mkdir -p "$BOT_DIR/logs"
        echo fixture-fence > "$BOT_DIR/logs/startup.log"
        check_marker() { [ "$(cat "$2")" = "$$" ] && echo "$1"; }
        bot_session_spawn() { check_marker spawn "$MARKER"; }
        confirm() { check_marker confirm "$MARKER"; }
    """ + fragment
    result = subprocess.run(
        ["/bin/bash", "-c", script, "start", str(native)],
        env=constructed_env(CLAUDLOBBY_ROOT=str(tmp_path), BOT_DIR=str(tmp_path / "worker"),
                            TMUX_SOCKET="com.example.worker", TMUX_SESSION="worker", TMUX_TMPDIR=str(tmp_path),
                            _native_mode=mode, _provider="codex", _session_command="unused", _start_cause="test",
                            LIB_DIR=str(tmp_path), CLAUDLOBBY_CLI="confirm", MARKER=str(marker),
                            BOT_LABEL="worker", PLANE_EMIT_DISABLED="1"),
        capture_output=True, text=True, timeout=10)
    if blocked:
        assert result.returncode == 3 and not result.stdout, result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "spawn",
            "com.example.worker resize-window -t =worker:0 -x 156 -y 45 ; "
            "set-window-option -u -t =worker:0 window-size",
            "confirm",
            "worker started",
        ]
        assert not marker.exists()
        # Use the actual post-fence check used for a channel-less managed bot.
        gate = subprocess.run(
            ["/bin/bash", "-c", '. "$1/lib-common.sh"; wait_bridge_ready "$2" 0 fixture-fence no_handle',
             "check", str(native), str(tmp_path / "worker")],
            env=constructed_env(CLAUDLOBBY_ROOT=str(tmp_path)), capture_output=True, text=True, timeout=10)
        assert gate.returncode == 0, gate.stderr
