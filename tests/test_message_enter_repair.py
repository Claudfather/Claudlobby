"""The receipt-gated idle Enter repair the transport defers to its owner (#2105).

A CLI delivery presses Enter once with verification off. When the receiver had
not submitted the message after the receipt wait, its box may still hold it: the
messaging operation owner then looks, and presses one Enter only when the box
holds this message's text (its trailer names it), or one paste chip in a box that
was empty just before the send, in a pane where pane_is_busy sees no running turn
and no menu is open; a second, only after another receipt wait, and only on the
same match. Never a third, never the payload again, and the repair is a Plane
fact.

The box is faked where the decision under test is the owner's (how many looks,
which receipt gates them); the native look itself runs against real tmux.
"""

import json
import shutil
from contextlib import contextmanager
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import assignment_delivery, message_operations, message_queries, message_transport
from claudlobby.__main__ import main
from claudlobby.message_queries import MessageIdentity, ReceiptObservation
from claudlobby.message_transport import TransportOutcome
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from claudlobby.recording_alerts import ChannelOutcome, RecordingAlertOutcome
from tests.package_fixtures import source_package
from tests.plane_fixtures import F as SCENE_FLEET, _scene
from tests.plane_setup import initialize_plane
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — short private activation root
from tests.test_releases import installed  # noqa: F401 — cold dependency
from tests.test_task_read_cli import active  # noqa: F401 — active private Plane fixture
from tests.test_message_write_cli import _assigned, _call, _delivery_call, _generated
from tests.test_plane_events_door import _events_cmd, _rows


class _Box:
    """The worker's input box: it holds the message until `needs` Enters reach it.

    press stands in for message_transport.press_held_enter (the native look),
    receipt for message_queries.receipt, which reads what the receiver submitted."""

    def __init__(self, *, needs=1, verdict="text", match="text", before="empty", comes_with=None):
        self.needs, self.verdict, self.match, self.before = needs, verdict, match, before
        self.comes_with = comes_with  # the receipt is late: only this read of it finds it
        self.enters, self.expects, self.befores, self.waits = 0, [], [], []

    @property
    def submitted(self):
        return self.verdict in ("text", "chip", "tail") and self.enters >= self.needs

    def read_box(self, package, destination, *, timeout=5, runner=None):
        return self.before

    def press(self, package, destination, *, message_id, expect=None, before=None, timeout=15,
              runner=None):
        self.expects.append(expect)
        self.befores.append(before)
        if self.verdict not in ("text", "chip", "tail"):
            return SimpleNamespace(verdict=self.verdict, pressed=False, match=None, reason=None)
        if self.submitted:
            return SimpleNamespace(verdict="not-held", pressed=False, match=None, reason=None)
        if expect is not None and expect != self.match:
            return SimpleNamespace(verdict="changed", pressed=False, match=self.match, reason=None)
        self.enters += 1
        return SimpleNamespace(verdict=self.verdict, pressed=True, match=self.match, reason=None)

    def receipt(self, ctx, message_id, *, destination, wait):
        assert destination == "bot:example/worker"
        self.waits.append(wait)
        sender = MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid)
        peer = ctx.bots["worker"]
        recipient = MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid)
        came = self.submitted if self.comes_with is None else len(self.waits) >= self.comes_with
        if came:
            return ReceiptObservation(message_id, str(ctx.root), sender, recipient, "received",
                                      "delivered", 0, None, None)
        return ReceiptObservation(message_id, str(ctx.root), sender, recipient, "missing",
                                  "unconfirmed", 8, "timeout", None)


def _held(monkeypatch, box, *, rc=0, reason=None):
    """The send is submitted (rc 0), withheld (rc 3, #1236), or pressed Enter and could not read the pane after it
    (rc 0 with a reason); the box decides the rest."""
    real = message_operations.send_message
    def wrapped(*args, **kwargs):
        def transport(*_, **native):
            status = "submitted" if rc == 0 and reason is None else "unknown"
            return TransportOutcome(status, "sha256:" + "a" * 64, 99, rc, reason)
        return real(*args, transport=transport,
                    notify=lambda *a, **k: RecordingAlertOutcome(
                        ChannelOutcome("submitted", True), ChannelOutcome("unconfigured", True)),
                    clear=lambda *a, **k: None, **kwargs)
    monkeypatch.setattr(message_operations, "send_message", wrapped)
    monkeypatch.setattr(message_transport, "press_held_enter", box.press, raising=False)
    monkeypatch.setattr(message_transport, "read_box", box.read_box, raising=False)
    monkeypatch.setattr(message_queries, "receipt", box.receipt)


def _send(capsys, root, *, expected):
    return _call(capsys, root, "--to", "worker", "--text", "Private held body",
                 "--request-id", str(uuid4()), expected=expected)


def test_a_held_delivery_gets_one_enter_and_is_received(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=1)
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    assert box.enters == 1, "the held delivery stayed held: no Enter reached the box"
    assert out["data"]["delivery"] == "received"
    repair = out["data"]["enter_repair"]
    assert (repair["pressed"], repair["match"], len(repair["attempts"])) == (1, "text", 1)
    assert box.expects == [None]


def test_the_recipe_a_second_enter_only_for_the_same_match(active, monkeypatch, capsys):
    # The first Enter can only strip the CR a swallowed Enter left (#1236); the
    # second submits. It is pressed only on the match the first look saw.
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=2, verdict="chip", match="chip#1")
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    assert box.enters == 2 and box.expects == [None, "chip#1"]
    # The receipt wait between the looks is the owner's 12 s, asked for after each press.
    # The first look already waited for the receipt.
    assert box.waits[0] == 10
    assert box.waits[1:] == [message_operations._REPAIR_RECHECK_S] * 2 == [12, 12]
    assert box.befores == ["empty", "empty"]
    assert out["data"]["delivery"] == "received"
    assert (out["data"]["enter_repair"]["pressed"], out["data"]["enter_repair"]["match"]) == (2, "chip")


def test_never_a_third_enter(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=99)
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=5)
    assert box.enters == 2 and len(box.expects) == 2
    assert out["error"]["code"] == "delivery_unknown"
    assert out["data"]["enter_repair"]["pressed"] == 2


@pytest.mark.parametrize("verdict", ["busy", "not-held", "glued", "not-shown", "chips"])
def test_no_enter_when_the_box_is_busy_menued_or_holds_other_text(active, monkeypatch, capsys, verdict):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(verdict=verdict)
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=5)
    assert box.enters == 0 and len(box.expects) == 1
    repair = out["data"]["enter_repair"]
    assert repair["pressed"] == 0 and repair["attempts"][0]["verdict"] == verdict
    assert repair["recording"] == "not_requested"


@pytest.mark.parametrize("verdict", ["busy", "not-held"])
def test_a_message_that_may_be_in_gets_a_second_wait_for_its_receipt(active, monkeypatch, capsys, verdict):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(verdict=verdict, comes_with=2)
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    assert out["data"]["delivery"] == "received"
    assert box.waits == [10, 12] and box.enters == 0 and len(box.expects) == 1
    repair = out["data"]["enter_repair"]
    assert (repair["pressed"], repair["recording"]) == (0, "not_requested")
    assert [look["verdict"] for look in repair["attempts"]] == [verdict]


def test_a_message_that_went_in_with_the_first_enter_gets_it_too(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(comes_with=3)
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    assert out["data"]["delivery"] == "received"
    assert box.enters == 1 and len(box.expects) == 2
    # As long as two Enters take, and no longer: the time a send from another computer gets counts on it.
    assert box.waits == [10, 12, 12]


@pytest.mark.parametrize("verdict", sorted(message_transport._VERDICTS - {"text", "chip", "tail"}))
def test_only_a_message_that_may_be_in_is_waited_for_again(verdict):
    waits, looks = [], []
    missing = SimpleNamespace(receipt_observation="missing")

    def press(package, destination, **options):
        looks.append(options)
        return SimpleNamespace(verdict=verdict, pressed=False, match=None, reason=None)

    repair, observed = message_operations.repair_held_delivery(
        SimpleNamespace(peer_destination=None), None, "msg_" + "e" * 32, first=missing, press=press,
        observe=lambda wait: waits.append(wait) or missing,
        record=lambda *args: pytest.fail("no Enter was pressed, so there is nothing to record"))
    assert waits == ([message_operations._REPAIR_RECHECK_S] if verdict in ("busy", "not-held") else [])
    assert len(looks) == 1 and repair.pressed == 0 and observed is missing


def test_no_look_while_the_receipt_proof_is_still_queued(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=1)
    _held(monkeypatch, box)
    def queued(ctx, message_id, *, destination, wait):
        observed = box.receipt(ctx, message_id, destination=destination, wait=wait)
        return replace(observed, receipt_observation="unavailable")
    monkeypatch.setattr(message_queries, "receipt", queued)
    out = _send(capsys, root, expected=5)
    assert box.expects == [] and "enter_repair" not in out["data"]


def test_a_withheld_enter_rc3_is_repaired_once_the_box_holds_it(active, monkeypatch, capsys):
    # #1236's rc 3: the box never showed the payload, so the transport withheld
    # its Enter. On main the command stops there; the text can still land.
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=1)
    _held(monkeypatch, box, rc=3)
    out = _send(capsys, root, expected=0)
    assert box.enters == 1 and out["data"]["delivery"] == "received"


WITHHELD = "the box never showed the end of the text"
UNSEEN = "recipient pane could not be read after Enter was pressed; whether it took the text is not known"


without_a_receipt = pytest.mark.parametrize(("code", "why", "box", "said"), [
    (3, WITHHELD, {"verdict": "chips"}, f"was typed, but the send did not submit it: {WITHHELD}"),
    (3, WITHHELD, {"needs": 99}, "was typed, and Enter was pressed on a second look"),
    (0, UNSEEN, {"verdict": "unknown"}, f"was typed, but the send did not see it go in: {UNSEEN}"),
    (0, UNSEEN, {"needs": 99}, "was typed, and Enter was pressed on a second look"),
], ids=["withheld", "withheld-then-pressed", "unseen", "unseen-then-pressed"])


@without_a_receipt
def test_a_message_that_nobody_saw_go_in_is_not_answered_as_submitted(active, monkeypatch, capsys, code, why, box, said):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    _held(monkeypatch, _Box(**box), rc=code, reason=why)
    out = _send(capsys, root, expected=5)
    assert out["data"]["transport_reason"] == why
    assert out["error"]["message"].endswith(f". message {said}; final receiver proof is incomplete")


def test_a_receipt_read_that_fails_after_the_repairs_enter_blames_only_the_send(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=99)
    _held(monkeypatch, box, rc=3, reason=WITHHELD)
    def receipt(ctx, message_id, **kwargs):
        if box.enters:
            raise sqlite3.OperationalError("database is locked")
        return box.receipt(ctx, message_id, **kwargs)
    monkeypatch.setattr(message_queries, "receipt", receipt)
    out = _send(capsys, root, expected=5)
    assert box.enters == 1
    assert out["error"]["message"].endswith(
        f". message was typed, but the send did not submit it: {WITHHELD}; final receipt proof is unavailable")


@without_a_receipt
def test_an_assignment_that_nobody_saw_go_in_is_not_answered_as_submitted(
        active, monkeypatch, capsys, tmp_path, code, why, box, said):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    body = tmp_path / "assignment.txt"
    body.write_text("Private assignment delivery", encoding="utf-8")
    box = _Box(**box)
    real = assignment_delivery.deliver
    def injected(*args, **kwargs):
        return real(*args, transport=lambda *_, **__: TransportOutcome(
            "unknown", "sha256:" + "a" * 64, 99, code, why), **kwargs)
    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    monkeypatch.setattr(message_transport, "press_held_enter", box.press, raising=False)
    monkeypatch.setattr(message_transport, "read_box", box.read_box, raising=False)
    monkeypatch.setattr(message_queries, "receipt", box.receipt)
    out = _delivery_call(capsys, root, assigned.assignment_id, "--file", str(body),
                         "--request-id", str(uuid4()), expected=5)
    assert out["data"]["reason"] == why
    assert out["error"]["message"].endswith(f". assignment {said}; final receiver proof is incomplete")


def test_an_assignment_delivery_held_in_the_box_is_repaired(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    body = tmp_path / "assignment.txt"
    body.write_text("Private assignment delivery", encoding="utf-8")
    box = _Box(needs=2)
    real = assignment_delivery.deliver
    def injected(*args, **kwargs):
        def transport(*_, **native):
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)
        return real(*args, transport=transport, **kwargs)
    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    monkeypatch.setattr(message_transport, "press_held_enter", box.press, raising=False)
    monkeypatch.setattr(message_transport, "read_box", box.read_box, raising=False)
    monkeypatch.setattr(message_queries, "receipt", box.receipt)
    out = _delivery_call(capsys, root, assigned.assignment_id, "--file", str(body),
                         "--request-id", str(uuid4()), expected=0)
    assert box.enters == 2 and out["data"]["delivery"] == "received"


def test_the_box_read_before_the_send_reaches_every_look(active, monkeypatch, capsys):
    """Option (c): the owner reads the recipient's box once, just before its send,
    and gives that read to each look, which presses a chip only on an empty one."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=99, before="held")
    _held(monkeypatch, box)
    _send(capsys, root, expected=5)
    assert box.befores == ["held", "held"]


def test_a_press_is_recorded_even_when_the_receipt_read_after_it_raises():
    """vera's item 2: a receipt read that raises after the press (her probe: a
    locked database) used to leave the press unrecorded. It is recorded, then the
    error goes on up."""
    recorded = []
    first = SimpleNamespace(receipt_observation="missing")

    def press(package, destination, *, message_id, expect=None, before=None):
        return SimpleNamespace(verdict="text", pressed=True, match="text", reason=None)

    def observe(wait):
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        message_operations.repair_held_delivery(
            SimpleNamespace(peer_destination=None), None, "msg_" + "e" * 32, observe=observe,
            first=first, press=press, record=lambda *args: recorded.append(args) or "committed")
    assert len(recorded) == 1
    _route, message_id, attempts, observed = recorded[0]
    assert message_id == "msg_" + "e" * 32 and [a.pressed for a in attempts] == [True]
    assert observed is first


def test_the_repair_is_a_fleet_event_with_its_match_and_every_look(active, monkeypatch, capsys):
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(needs=2, verdict="chip", match="chip#3")
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    assert out["data"]["enter_repair"]["recording"] == "committed"
    with sqlite3.connect(db_file(root)) as conn:
        rows = conn.execute("SELECT subject_alias, detail FROM events WHERE event = 'delivery_enter_repaired'"
                            ).fetchall()
    assert len(rows) == 1
    alias, detail = rows[0]
    data = json.loads(detail)["data"]
    assert alias == "bot:example/worker"
    assert (data["msg_id"], data["match"], data["chip"], data["enters"]) == \
        (out["data"]["message_id"], "chip", "chip#3", 2)
    assert [look["pressed"] for look in data["attempts"]] == [True, True]
    assert data["receipt"] == "received"


def test_a_tail_press_is_recorded_with_its_own_match(active, monkeypatch, capsys):
    """A box taller than the pane (#3041): the repair is recorded as "tail", not as text."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    box = _Box(verdict="tail", match="tail")
    _held(monkeypatch, box)
    out = _send(capsys, root, expected=0)
    repair = out["data"]["enter_repair"]
    assert (repair["pressed"], repair["match"], repair["recording"]) == (1, "tail", "committed")
    with sqlite3.connect(db_file(root)) as conn:
        [(detail,)] = conn.execute("SELECT detail FROM events WHERE event = 'delivery_enter_repaired'"
                                   ).fetchall()
    data = json.loads(detail)["data"]
    assert (data["match"], data["enters"]) == ("tail", 1)


def test_the_repair_fact_is_listed_where_an_operator_looks(tmp_path):
    """`event list --type delivery_enter_repaired` shows the fact on the recipient,
    with its match and both looks. The door reads the plane through the active
    release's matcher, which the private plane scene installs and the activation
    fixture above does not, so the door is asked here."""
    root, _paths, _, _ = _scene(tmp_path)
    initialize_plane(root)
    route = SimpleNamespace(peer_destination=SimpleNamespace(fleet=SCENE_FLEET),
                            peer=SimpleNamespace(alias=f"bot:{SCENE_FLEET}/w1"),
                            caller=SimpleNamespace(alias=f"bot:{SCENE_FLEET}/w2"),
                            selected=SimpleNamespace(paths=SimpleNamespace(root=root)))
    looks = tuple(message_operations.EnterRepairAttempt(at, "chip", True, "chip#3", None)
                  for at in ("2026-10-03T00:00:00+00:00", "2026-10-03T00:00:12+00:00"))
    received = SimpleNamespace(receipt_observation="received")
    message_id = "msg_" + "d" * 32
    assert message_operations._record_enter_repair(route, message_id, looks, received) == "committed"
    items = _rows(_events_cmd(root, "--json", "--type", "delivery_enter_repaired"))
    assert [(item["bot"], item["type"]) for item in items] == [("w1", "delivery_enter_repaired")]
    fact = items[0]["data"]
    assert (fact["msg_id"], fact["match"], fact["chip"], fact["enters"], fact["receipt"]) == \
        (message_id, "chip", "chip#3", 2, "received")


# --- the native look, on real tmux ---------------------------------------------------

MSG = "msg_" + "c" * 32
NBSP = " "
RULE = "─" * 60


def _frame(*box_lines, above=("● Done.",)):
    first, *rest = box_lines
    return "\n".join([*above, "", RULE, f"❯{NBSP}{first}", *(f"  {line}" for line in rest),
                      RULE, "  ⏵⏵ auto mode on (shift+tab to cycle)"]) + "\n"


HELD = _frame(f"[Claudlobby ordinary message] Message: {MSG} From: bot:f/dara", f"⟦plane:{MSG}⟧")
BUSY = _frame(f"[Claudlobby ordinary message] Message: {MSG} body", f"⟦plane:{MSG}⟧",
              above=("✻ Cogitating… (12s · esc to interrupt)",))
MENU = _frame("1. Yes, try it", "2. Not now", "Enter to confirm · Esc to cancel")
OTHER = _frame("[Claudlobby ordinary message] Message: msg_" + "d" * 32 + " body", "⟦plane:msg_" + "d" * 32 + "⟧")
# claude 2.1.285 draws a running turn's activity line and, mostly, no interrupt hint.
LIVE_BUSY = _frame(f"[Claudlobby ordinary message] Message: {MSG} body", f"⟦plane:{MSG}⟧",
                   above=("✻ Transmogrifying…",))
CHIP3 = _frame("[Pasted text #3 +2 lines]")
CHIP3_WRAPPED = _frame("[Pasted", "text #3 +1 line]")
EMPTY = _frame("")

# A box taller than the pane (#3041): a "↑ N more" border stands in place of its first
# rows, the prompt line among them; the rows in view are the message's tail.
MARK = "─── ↑ 22 more " + "─" * 30 + " NAME-20261126-1600 ─"


def _marked(*rows, above=("● Done.", "")):
    return "\n".join([*above, MARK, *(f"  {row}" for row in rows), RULE, "",
                      "  ⏵⏵ auto mode on · 3 shells"]) + "\n"


TAIL = _marked("xxxx xxxx xx xxx.", f"the rest of the message ⟦plane:{MSG}⟧")
TAIL_UNDER_PROMPT = _marked("xxxx", f"end ⟦plane:{MSG}⟧", above=(f"❯{NBSP}", ""))


@contextmanager
def _stub_pane(frame, *, session="worker", stub="held-box-stub.py"):
    """A real tmux pane drawing <frame> through the held-box stub, or another of the
    fixtures' stubs that draws a frame file the same way, which logs every key it
    receives. Yields a destination maker (a session name), the key log and the
    package whose native helper is this checkout's. The frame is the destination
    root's frame.txt."""
    tmux = shutil.which("tmux")
    assert tmux, "the native look requires tmux"
    stub = Path(__file__).resolve().parent / "fixtures" / stub
    with TemporaryDirectory(prefix="cl-rep-", dir="/tmp") as scratch:
        root = Path(scratch)
        sockets, home = root / "s", root / "h"
        sockets.mkdir()
        home.mkdir()
        (root / "frame.txt").write_text(frame, encoding="utf-8")
        log = root / "keys.log"
        log.write_bytes(b"")
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin", "HOME": str(home),
               "TMUX_TMPDIR": str(sockets), "TMPDIR": str(sockets), "LANG": "C.UTF-8"}
        socket = "private-held"
        subprocess.run([tmux, "-L", socket, "-f", "/dev/null", "new-session", "-d", "-x", "200", "-y", "40",
                        "-s", session, f"python3 {stub} {root / 'frame.txt'} {log}"], env=env, check=True)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                shown = subprocess.run([tmux, "-L", socket, "capture-pane", "-p", "-t", session], env=env,
                                       capture_output=True, text=True).stdout
                if "auto mode on" in shown:
                    break
                time.sleep(0.1)
            package = replace(source_package(),
                              native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts")
            yield ((lambda name=session: message_transport.TransportDestination(
                root, "fleet", socket, name, sockets)), log, package)
        finally:
            subprocess.run([tmux, "-L", socket, "kill-server"], env=env, capture_output=True, timeout=5)


@pytest.mark.parametrize(("frame", "expect", "verdict", "keys"), [
    (HELD, None, "text", b"\r"),
    (HELD, "chip#2", "changed", b""),
    (BUSY, None, "busy", b""),
    (MENU, None, "not-held", b""),
    (OTHER, None, "not-shown", b""),
    (LIVE_BUSY, None, "busy", b""),
], ids=["held", "held-but-not-the-earlier-match", "busy", "menu", "another-message",
        "busy-live-frame-no-hint"])
def test_the_native_look_presses_one_enter_only_on_a_box_holding_this_message(frame, expect, verdict, keys):
    with _stub_pane(frame) as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination(), message_id=MSG,
                                                     expect=expect, timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed) == (verdict, keys == b"\r"), outcome
        assert log.read_bytes() == keys


_HOLD_LOCK = """import fcntl, os, sys, time
f = open(sys.argv[1], "a+")
fcntl.flock(f, fcntl.LOCK_EX)
f.seek(0)
f.truncate()
f.write("pid=%d since=test bot=external-holder door=test what=payload\\n" % os.getpid())
f.flush()
open(sys.argv[2], "w").close()
time.sleep(float(sys.argv[3]))
"""


def _send_lock_file(package, destination) -> str:
    """The pane's send lock file, as the shipped _pane_send_lock_file names it for the bare
    session, with its directory made."""
    lock = subprocess.run(
        ["bash", "-c", '. "$1/lib-common.sh" >/dev/null 2>&1; _pane_send_lock_file "$2" "$3"; '
         'printf %s "${_PANE_SEND_LOCK_FILE:-}"', "lock-file", str(package.native), destination.socket,
         destination.session],
        env={"PATH": "/usr/bin:/bin", "CLAUDLOBBY_ROOT": str(destination.root), "LC_ALL": "C"},
        capture_output=True, text=True, timeout=10).stdout
    assert lock.startswith(str(destination.root)), f"no lock file named under the destination root: {lock!r}"
    Path(lock).parent.mkdir(parents=True, exist_ok=True)
    return lock


def test_the_native_look_waits_for_the_recipients_send_lock():
    """#2036: the owner's repair Enter is a keystroke like any other. While another
    sender holds the pane's send lock, the look presses nothing; once the lock is
    free it looks and presses under it, so its Enter cannot land inside another
    sender's chunks. The lock file is the shipped helper's, for the bare session."""
    with _stub_pane(HELD) as (destination, log, package):
        dest = destination()
        lock = _send_lock_file(package, dest)
        held = Path(lock).parent / "held"
        holder = subprocess.Popen([sys.executable, "-c", _HOLD_LOCK, lock, str(held), "30"])
        try:
            deadline = time.monotonic() + 10
            while not held.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert held.exists(), "the holder never took the lock"
            outcome = message_transport.press_held_enter(package, dest, message_id=MSG, timeout=15)
            time.sleep(0.5)
            assert (outcome.verdict, outcome.pressed) == ("unknown", False), outcome
            assert log.read_bytes() == b""
        finally:
            holder.kill()
            holder.wait(timeout=5)
        outcome = message_transport.press_held_enter(package, dest, message_id=MSG, timeout=15)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed) == ("text", True), outcome
        assert log.read_bytes() == b"\r"


@pytest.mark.parametrize("frame", [CHIP3, CHIP3_WRAPPED], ids=["one-row", "broken-over-two-rows"])
def test_the_native_look_names_the_chip_it_presses(frame):
    """vera's (a): the match names the chip's own number, the one a second look must see."""
    with _stub_pane(frame) as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination(), message_id=MSG,
                                                     before="empty", timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed, outcome.match) == ("chip", True, "chip#3"), outcome
        assert log.read_bytes() == b"\r"


@pytest.mark.parametrize("before", ["held", "unknown", None])
def test_a_lone_chip_is_pressed_only_when_the_box_was_empty_before_the_send(before):
    """Option (c): a chip carries no message id, so the look presses one only when
    the owner's read just before its send found the box empty."""
    with _stub_pane(CHIP3) as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination(), message_id=MSG,
                                                     before=before, timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed) == ("chip-unproven", False), outcome
        assert log.read_bytes() == b""


@pytest.mark.parametrize("expect", [None, "tail"], ids=["first-look", "second-look"])
def test_the_native_look_presses_the_tail_of_a_box_taller_than_the_pane(expect):
    """Its first rows out of view, the box ends with this message's trailer, the only
    one in view, and was empty before the send: one Enter, the match "tail"."""
    with _stub_pane(TAIL) as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination(), message_id=MSG,
                                                     expect=expect, before="empty", timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed, outcome.match) == ("tail", True, "tail"), outcome
        assert log.read_bytes() == b"\r"


@pytest.mark.parametrize("before", ["held", "unknown", None])
def test_a_tail_is_pressed_only_when_the_box_was_empty_before_the_send(before):
    """The rows above the border are out of view, so, as for a chip, the look presses
    only when the owner's read just before its send found the box empty."""
    with _stub_pane(TAIL) as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination(), message_id=MSG,
                                                     before=before, timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed) == ("tail-unproven", False), outcome
        assert log.read_bytes() == b""


def test_the_native_look_reads_only_the_exact_session():
    """vera's (b): asked for `work` while only `worker` exists, the look reads and
    presses nothing; a target matched by prefix would read the other pane."""
    with _stub_pane(HELD, session="worker") as (destination, log, package):
        outcome = message_transport.press_held_enter(package, destination("work"), message_id=MSG,
                                                     timeout=10)
        time.sleep(0.5)
        assert (outcome.verdict, outcome.pressed) == ("unknown", False), outcome
        assert log.read_bytes() == b""


@pytest.mark.parametrize(("frame", "state"), [
    (HELD, "held"), (EMPTY, "empty"), (TAIL, "held"), (TAIL_UNDER_PROMPT, "held"),
], ids=["held", "empty", "tall-box", "tall-box-under-an-empty-prompt-line"])
def test_read_box_says_whether_the_box_holds_text_before_a_send(frame, state):
    with _stub_pane(frame) as (destination, log, package):
        assert message_transport.read_box(package, destination(), timeout=10) == state
        assert message_transport.read_box(package, destination("absent"), timeout=10) == "unknown"
        assert log.read_bytes() == b""


# Recorded from read_box (ordinary and busy-aware) and place_for_a_message
# on ad7f33e7a with only pane_capture replaced by each saved screen.
_FIXTURES = Path(__file__).parent / "fixtures"
_READS = json.loads((_FIXTURES / "pane-reads.json").read_text())


@pytest.mark.parametrize(("screen", "place"), [(name, row[2]) for name, row in _READS.items()])
def test_a_recorded_screen_is_a_place_for_a_message_only_with_an_empty_input_box(screen, place):
    frame = (_FIXTURES / "pane-states" / f"{screen}.txt").read_text()
    assert _place(frame) == place
    state = message_transport.pane_state.classify(frame)
    assert [state.box(), state.box(busy=True)] == _READS[screen][:2]


@pytest.mark.parametrize("prompt", ["user@host ~ % ", "user@host:~$ ", "❯ ", "> "])
def test_a_shell_is_no_place_for_a_message(prompt):
    assert _place(f"Last login: Mon Dec 21 09:00:00 on ttys001\n{prompt}\n") == "none"


def _place(frame):
    def runner(command, *, env, **kwargs):
        assert command == ["tmux", "-L", "socket", "capture-pane", "-t", "=worker:", "-p", "-e"]
        assert env["TMUX_TMPDIR"] == str(root)
        return subprocess.CompletedProcess(command, 0, frame.encode())

    root = Path(__file__).resolve().parents[1]
    return message_transport.place_for_a_message(
        replace(source_package(), native=root / "claudlobby/_runtime_scripts"),
        message_transport.TransportDestination(root, "fleet", "socket", "worker", root), runner=runner)


def test_the_place_for_a_message_is_read_from_the_exact_session():
    with _stub_pane(EMPTY) as (destination, log, package):
        assert message_transport.place_for_a_message(package, destination(), timeout=10) == "empty"
        assert message_transport.place_for_a_message(package, destination("absent"), timeout=10) == "unknown"
        assert log.read_bytes() == b""


def test_the_box_is_read_before_the_send_and_handed_to_every_look_on_message_send(
    active, monkeypatch, capsys
):
    """Option (c)'s ORDER and hand-over on the message path: the stub box answers the read, the wrapped send marks the send."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    events = []
    box = _Box(needs=2, verdict="chip", match="chip#1", before="empty")
    real_read = box.read_box

    def read_box(*args, **kwargs):
        events.append("read")
        return real_read(*args, **kwargs)

    box.read_box = read_box
    _held(monkeypatch, box)
    inner = message_operations.send_message

    def ordered(*args, **kwargs):
        events.append("send")
        return inner(*args, **kwargs)

    monkeypatch.setattr(message_operations, "send_message", ordered)
    out = _send(capsys, root, expected=0)
    assert events == ["read", "send"], "the box is read once, before the send"
    assert box.befores == ["empty", "empty"] and out["data"]["delivery"] == "received"


def test_the_box_is_read_before_the_send_and_handed_to_every_look_on_assignment_delivery(
    active, monkeypatch, capsys, tmp_path
):  # noqa: F811
    """The same pin on the assignment path, the one that carries long bodies (the chips): the suite's other test there never reads what the look was given."""
    root, host = active
    _generated(monkeypatch, root, host.installation)
    ctx, task, assigned = _assigned(root)
    body = tmp_path / "assignment.txt"
    body.write_text("Private assignment delivery", encoding="utf-8")
    events = []
    box = _Box(needs=2, verdict="chip", match="chip#1", before="empty")
    real_read = box.read_box

    def read_box(*args, **kwargs):
        events.append("read")
        return real_read(*args, **kwargs)

    box.read_box = read_box
    real = assignment_delivery.deliver

    def injected(*args, **kwargs):
        events.append("send")

        def transport(*_, **native):
            return TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)

        return real(*args, transport=transport, **kwargs)

    monkeypatch.setattr(assignment_delivery, "deliver", injected)
    monkeypatch.setattr(message_transport, "press_held_enter", box.press, raising=False)
    monkeypatch.setattr(message_transport, "read_box", box.read_box, raising=False)
    monkeypatch.setattr(message_queries, "receipt", box.receipt)
    out = _delivery_call(
        capsys,
        root,
        assigned.assignment_id,
        "--file",
        str(body),
        "--request-id",
        str(uuid4()),
        expected=0,
    )
    assert events == ["read", "send"], "the box is read once, before the send"
    assert box.befores == ["empty", "empty"] and out["data"]["delivery"] == "received"


# --- a repeated request that sends nothing itself ------------------------------------

_WAYS = ["report", "unlinked-report", "message", "assignment-delivery"]


class _Repeated:
    """One command, run again under its own request ID. The transport is a stand-in and no receipt comes unless ``received``;
    the box reads empty before each run. ``look`` answers a look at the box, else it holds nothing to submit."""

    def __init__(self, way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
        self.root, host = active
        self.capsys, self.sends, self.befores, self.look = capsys, [], [], None
        self.received, self.waits = False, []
        self.comes_with = None  # the receipt is late: only this read of it finds it
        self.outcomes = [TransportOutcome("submitted", "sha256:" + "a" * 64, 99, 0)] * 2
        self.native_look = message_transport.press_held_enter
        monkeypatch.setattr(message_transport, "read_box", self.read_box)
        monkeypatch.setattr(message_transport, "press_held_enter", self.press)
        monkeypatch.setattr(message_queries, "receipt", self.receipt)
        quiet = {"notify": lambda *a, **k: RecordingAlertOutcome(
                     ChannelOutcome("submitted", True), ChannelOutcome("unconfigured", True)),
                 "clear": lambda *a, **k: None}
        _generated(monkeypatch, self.root, host.installation)
        request = ("--request-id", str(uuid4()))
        if way == "message":
            self.native(monkeypatch, message_operations, "send_message", **quiet)
            self.command = ("message", "send", "--to", "worker", "--text", "Private body", *request)
            return
        _ctx, _task, assigned = _assigned(self.root)
        if way == "assignment-delivery":
            self.native(monkeypatch, assignment_delivery, "deliver")
            body = tmp_path / "assignment.txt"
            body.write_text("Private assignment delivery", encoding="utf-8")
            self.command = ("assignment", "deliver", assigned.assignment_id, "--file", str(body), *request)
            return
        _generated(monkeypatch, self.root, host.installation, bot="worker")
        if way == "report":
            self.native(monkeypatch, message_operations, "send_committed_native_attempt")
            self.command = ("assignment", "progress", assigned.assignment_id, "--summary", "Half done", *request)
        else:
            self.native(monkeypatch, message_operations, "send_unlinked_report", **quiet)
            self.command = ("fleet", "reports", "submit", "--status", "completed", "--summary", "Done", *request)

    def native(self, monkeypatch, owner, name, **extra):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *a, **k: real(*a, transport=self.transport, **extra, **k))

    def transport(self, package, destination, *, message_id, body, **options):
        self.sends.append(message_id)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def read_box(self, package, destination, **options):
        return "empty"

    def press(self, package, destination, *, before=None, **options):
        self.befores.append(before)
        if self.look is not None:
            return self.look(before=before, **options)
        return SimpleNamespace(verdict="not-held", pressed=False, match=None, reason=None)

    def receipt(self, ctx, message_id, *, destination, wait):
        self.waits.append(wait)
        peer = ctx.bots[destination.rsplit("/", 1)[1]]
        return ReceiptObservation(message_id, str(ctx.root),
                                  MessageIdentity(ctx.caller.uid, ctx.caller.alias, ctx.caller_fleet_uid),
                                  MessageIdentity(peer.uid, peer.alias, ctx.fleet_uid),
                                  *(("received", "delivered", 0, None, None)
                                    if self.received or len(self.waits) == self.comes_with else
                                    ("missing", "unconfirmed", 8, "timeout", None)))

    def run(self, *more, expected=5):
        """Without a receipt a run answers that the delivery is not confirmed."""
        assert main(["--root", str(self.root), "--json", *self.command, *more]) == expected
        return json.loads(self.capsys.readouterr().out)["data"]


class _Ended(BaseException):
    """The process ends here."""


def _unseen():
    """The text was typed and Enter pressed; then the pane could not be read."""
    return TransportOutcome("unknown", "sha256:" + "a" * 64, 99, 0, UNSEEN)


@pytest.mark.parametrize("way", _WAYS)
def test_a_send_that_could_not_read_the_pane_after_its_enter_waits_for_the_receipt(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, _unseen())
    asked.received = True
    said = asked.run(expected=0)
    assert (said["transport"], said["notification" if way == "report" else "delivery"]) == ("unknown", "received")
    assert asked.waits == [10] and asked.befores == []


@pytest.mark.parametrize("way", _WAYS)
def test_without_that_receipt_it_looks_at_the_box_again_and_names_the_reason(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, _unseen())
    said = asked.run()
    assert (said["transport"], said["notification" if way == "report" else "delivery"]) == ("unknown", "unknown")
    assert said["reason" if way == "assignment-delivery" else "transport_reason"] == UNSEEN
    assert asked.waits == [10, 12] and asked.befores == ["empty"]


@pytest.mark.parametrize("way", _WAYS)
def test_a_late_receipt_counts_for_every_command_that_looks_at_the_box(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.comes_with = 2
    said = asked.run(expected=0)
    assert said["notification" if way == "report" else "delivery"] == "received"
    assert asked.waits == [10, 12] and asked.befores == ["empty"] and len(asked.sends) == 1


@pytest.mark.parametrize("way", _WAYS)
def test_a_retry_of_such_a_send_types_nothing_once_its_receipt_is_on_record(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, _unseen())
    first = asked.run()["message_id"]
    emit_batch(asked.root, [{"event_type": "transmission", "fleet": "example", "emitter": "receiver-test",
                             "payload": {"msg_id": first, "attempt_no": 1, "carrier": "tmux", "state": "received",
                                         "destination": "bot:example/" + ("manager" if "report" in way else "worker"),
                                         "received_sha256": "sha256:" + "a" * 64, "received_bytes": 99}}],
               require_commit=True)
    asked.run("--retry-uncertain", expected=4)
    assert asked.sends == [first]


@pytest.mark.parametrize(("status", "code"), [("submitted", 0), ("unknown", 3), ("unknown", 0)],
                         ids=["submitted", "typed-without-enter", "typed-and-not-seen-after-enter"])
@pytest.mark.parametrize("way", _WAYS)
def test_only_a_run_that_sends_hands_on_what_the_box_showed_before(way, status, code, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, TransportOutcome(status, "sha256:" + "a" * 64, 99, code))
    asked.run()
    asked.run()
    assert len(asked.sends) == 1 and asked.befores == ["empty", None]


@pytest.mark.parametrize("way", _WAYS)
def test_an_allowed_retry_sends_and_hands_it_on_like_a_first_send(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, TransportOutcome("failed", reason="recipient pane showed a menu; nothing was sent"))
    asked.run()
    assert asked.befores == [], "a refused send has nothing to look for"
    asked.run("--retry-uncertain")
    assert len(asked.sends) == 2 and asked.befores == ["empty"]


@pytest.mark.parametrize("way", _WAYS)
def test_a_repeat_of_a_run_that_ended_in_its_send_sends_nothing_and_presses_nothing(way, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    """The first run ended before it could record whether it sent. The repeat doesn't send either, so it has nothing to look for."""
    asked = _Repeated(way, active, monkeypatch, capsys, tmp_path)
    asked.outcomes.insert(0, _Ended())
    with pytest.raises(_Ended):
        asked.run()
    capsys.readouterr()
    again = asked.run()
    assert again["replayed"] is True and again["transport"] == "unknown"
    assert len(asked.sends) == 1 and asked.befores == []


def test_a_report_recorded_by_a_run_that_ended_before_its_send_is_sent_like_a_first_one(active, monkeypatch, capsys, tmp_path):  # noqa: F811
    """The report was recorded and its notice never tried: the repeat is the first run that sends."""
    asked = _Repeated("report", active, monkeypatch, capsys, tmp_path)

    def ends(*args, **options):
        raise _Ended

    with monkeypatch.context() as patch:
        patch.setattr(message_transport, "read_box", ends)
        with pytest.raises(_Ended):
            asked.run()
    capsys.readouterr()
    again = asked.run()
    assert again["replayed"] is True and len(asked.sends) == 1 and asked.befores == ["empty"]


@pytest.mark.parametrize(("frame", "verdict", "keys"), [
    (lambda own: _frame(f"[Claudlobby linked report] Message: {own} body", f"⟦plane:{own}⟧"), "text", b"\r\r"),
    (lambda own: _frame("[Pasted text #3 +1 lines]"), "chip-unproven", b""),
    (lambda own: _marked("xxxx xxxx xx xxx.", f"the rest of the report ⟦plane:{own}⟧"), "tail-unproven", b""),
], ids=["its-own-message-id", "a-collapsed-block", "taller-than-the-window"])
def test_a_repeat_that_sends_nothing_presses_enter_only_on_its_own_message_id(
        frame, verdict, keys, active, monkeypatch, capsys, tmp_path):  # noqa: F811
    """In a real window, which goes on showing the same box: two looks, so two Enters at most. The answer names what the look found."""
    asked = _Repeated("report", active, monkeypatch, capsys, tmp_path)
    asked.run()
    with _stub_pane(frame(asked.sends[0])) as (destination, log, package):
        asked.look = lambda **options: asked.native_look(package, destination(), **options)
        again = asked.run()
        time.sleep(0.5)
        assert log.read_bytes() == keys
    assert again["enter_repair"]["attempts"][0]["verdict"] == verdict
    assert again["enter_repair"]["pressed"] == len(keys) and again["notification"] == "submitted"


def test_read_box_answers_unknown_on_every_failure(tmp_path):  # noqa: F811
    """read_box is the proof a chip press rests on: a timeout, a launch error, a failed observation and a garbled answer must all read unknown, never empty."""
    package = replace(
        source_package(),
        native=Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts",
    )
    destination = message_transport.TransportDestination(
        tmp_path, "fleet", "private-none", "worker", tmp_path
    )

    def raising(exc):
        def runner(*args, **kwargs):
            raise exc

        return runner

    for failure in (
        subprocess.TimeoutExpired("native", 5),
        OSError("boom"),
        message_transport._StartedFailure("lost"),
    ):
        assert (
            message_transport.read_box(package, destination, runner=raising(failure))
            == "unknown"
        ), failure
    for rc, stdout in ((1, EMPTY.encode()), (1, b""), (0, b"\xff"), (0, b"\x00")):
        def runner(*args, **kwargs):
            return SimpleNamespace(returncode=rc, stdout=stdout)
        assert message_transport.read_box(package, destination, runner=runner) == "unknown"

    calls = []
    def plain_fallback(command, *, timeout, **kwargs):
        calls.append((command, timeout))
        return SimpleNamespace(returncode=0, stdout=b"\x1b(0" if "-e" in command else HELD.encode())

    assert message_transport.read_box(package, destination, runner=plain_fallback) == "held"
    first, second = calls
    assert first[0] == second[0] + ["-e"] and 0 < second[1] <= first[1] <= 5


@pytest.mark.parametrize("words,place", [
    ("\x1b[2mAsk for anything", "empty"), ("\x1b[7mA\x1b[27;2msk for anything", "empty"),
    ("Ask\x1b[2m for anything", "held"), ("\x1b[2m[Pasted text #1]", "held"),
    ("\x1b[2m1. Yes, try it", "menu"), ("\x1b[38;5;2mtyped text", "held"),
])
def test_only_an_unedited_faint_suggestion_leaves_the_box_empty(words, place):
    assert _place(_frame(words + "\x1b[0m")) == place
