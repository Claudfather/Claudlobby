"""The timer of the task recheck: what its look at the manager's input box says after a send, and how a run ends."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import application_tasks, message_operations, message_transport, operation_context, stop_record
from claudlobby import task_recheck
from claudlobby.__main__ import main
from claudlobby.message_transport import TransportOutcome
from claudlobby.paths import tmux_socket_for_bot
from claudlobby.plane.db import db_file
from claudlobby.plane.emit_api import emit_batch
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — for active
from tests.package_fixtures import source_package
from tests.test_message_enter_repair import TAIL, _frame
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_stop_record import _unit
from tests.test_task_recheck import _admit, _recheck
from tests.test_task_write_cli import active  # noqa: F401 — shared private activated fixture

REPO = Path(__file__).resolve().parents[1]
SCREENS = REPO / "tests/fixtures/pane-states"
# A box whose first row is blank, and one that has outgrown the screen: neither its prompt line nor its rule is in view.
BLANK_FIRST_ROW = _frame("", "a second row of text")
OUTGROWN = "\n".join(f"  row {number} of a long text" for number in range(12)) + "\n"


def _on_a_screen(frame, *, readable=True):
    """Return a frame at the tmux boundary. Exercise the real reader."""
    def runner(command, **_):
        assert command[3] == "capture-pane"
        return subprocess.CompletedProcess(command, 0 if readable else 1, frame.encode(), b"")
    return runner


def _seen(tmp_path, frame, *, conf="", **options):
    (tmp_path / "bot.conf").write_text(conf)
    return message_transport.box_after_a_send(
        replace(source_package(), native=REPO / "claudlobby/_runtime_scripts"),
        message_transport.TransportDestination(REPO, "fleet", "socket", "manager", REPO),
        tmp_path, **{"runner": _on_a_screen(frame), **options})


def _screen(name):
    return (SCREENS / f"{name}.txt").read_text()


@pytest.mark.parametrize(("frame", "seen"), [
    (_screen("input-clean-submit"), "empty"),
    (_screen("idle-placeholder"), "empty"),
    (_screen("compact-running-turn"), "emptybusy"),
    (_screen("input-queued-turn"), "emptybusy"),
    (_screen("input-typed-unsubmitted"), "held"),
    (TAIL, "held"),
    (_frame("typed text", above=("✻ Transmogrifying…",)), "heldbusy"),
], ids=["empty", "a suggestion", "empty under a turn", "queued behind a turn", "held", "held, taller than the screen",
        "held under a turn"])
def test_the_look_after_a_send_names_an_empty_and_a_held_box(tmp_path, frame, seen):
    assert _seen(tmp_path, frame) == seen


@pytest.mark.parametrize("frame", [
    OUTGROWN, BLANK_FIRST_ROW, _screen("menu-option"), _screen("usage-limit-menu"), _screen("predraw-empty"),
    _screen("unknown-output"), "user@host:~$ \n",
], ids=["outgrown", "a blank first row", "a menu", "the limit's menu", "a blank screen", "other output", "a shell"])
def test_the_look_after_a_send_answers_unknown_where_no_box_can_be_named(tmp_path, frame):
    """keepalive reads none of these as held either, so no page would come for them."""
    assert _seen(tmp_path, frame) == "unknown"


def test_a_look_that_fails_answers_unknown(tmp_path):
    def late(command, *, timeout, **_):
        raise subprocess.TimeoutExpired(command, timeout)

    frame = _screen("input-clean-submit")
    assert _seen(tmp_path, frame, runner=_on_a_screen(frame, readable=False)) == "unknown"
    assert _seen(tmp_path, frame, runner=late) == "unknown"


@pytest.mark.parametrize(("value", "seen"), [("0", "unpaged"), ("00", "unpaged"), ("60", "held"), ("soon", "held")])
def test_a_held_box_counts_as_held_only_while_its_page_is_on(tmp_path, value, seen):
    """fleet-pulse takes a value that is no number as its default."""
    conf = f"export OBSERVABILITY_INPUT_HELD_THRESHOLD={value}\n"
    assert _seen(tmp_path, _screen("input-typed-unsubmitted"), conf=conf) == seen
    assert _seen(tmp_path, _screen("input-clean-submit"), conf=conf) == "empty"


# --- the timer ------------------------------------------------------------------------

WIRE = "sha256:" + "a" * 64
SUBMITTED = TransportOutcome("submitted", WIRE, 99, 0)
NOTHING_TYPED = TransportOutcome("failed", reason="recipient's input box already holds text; nothing was typed")
CUT_OFF = TransportOutcome("unknown", reason="native submission timed out")
NO_ENTER = TransportOutcome("unknown", WIRE, 99, 3, "Enter not pressed")
EMPTY, HELD = _screen("input-clean-submit"), _screen("input-typed-unsubmitted")


@pytest.fixture
def timer(active, monkeypatch, capsys):  # noqa: F811
    """Runs of the generated timer over tasks of any age. The send ends as a case says, and the looks at the manager's
    pane read a made-up screen; the repair's look finds nothing it may press Enter on."""
    root, _release = active
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:operator")
    monkeypatch.setattr(application_tasks, "_RECEIPT_WAIT_S", 0)
    monkeypatch.setattr(message_operations, "_REPAIR_RECHECK_S", 0)
    recheck, strict = task_recheck.recheck, message_operations.send_committed_native_attempt
    monkeypatch.setattr(task_recheck, "recheck", lambda *a, **k: recheck(*a, **{**k, "max_age_h": 0}))
    run = SimpleNamespace(root=root, sent=[], looks=[])

    after = message_transport.box_after_a_send

    def observe(package, destination, bot_dir, **options):
        run.looks.append(bot_dir)
        return after(package, destination, bot_dir, **options)

    monkeypatch.setattr(message_transport, "box_after_a_send", observe)

    def receipt(digest=WIRE):
        emit_batch(root, [{"event_type": "transmission", "emitter": "t", "fleet": "example", "payload": {
            "msg_id": run.sent[-1], "attempt_no": 1, "carrier": "tmux", "destination": "manager",
            "state": "received", "received_bytes": 99, "received_sha256": digest}}])

    def prepare(outcome=SUBMITTED, screen=EMPTY, *, readable=True, received=None):
        def send(*args, **kwargs):
            def native(*_, **options):
                run.sent.append(options["message_id"])
                return outcome
            attempt = strict(*args, transport=native, **kwargs)
            if received is not None:
                receipt(received)
            return attempt

        look = _on_a_screen(screen, readable=readable)

        def pane(command, **options):
            if command[3] == "capture-pane":
                return look(command, **options)
            assert "repair" in command
            return subprocess.CompletedProcess(command, 0, b"repair-v1\tnot-held\t0\t-\n", b"")

        monkeypatch.setattr(message_operations, "send_committed_native_attempt", send)
        monkeypatch.setattr(message_transport, "_run", pane)

    def tick(*args, **options):
        prepare(*args, **options)
        status = main(["--root", str(root), "_task-recheck-tick", "example"])
        said = capsys.readouterr()
        return status, said.out + said.err

    run.prepare, run.tick, run.receipt = prepare, tick, receipt
    run.admit = lambda title="Needs review": _admit(capsys, root, title)
    return run


def _request(root, message_id):
    with sqlite3.connect(db_file(root)) as conn:
        ref, = conn.execute("SELECT source_ref FROM communications WHERE msg_id=?", (message_id,)).fetchone()
    return ref.rsplit(":", 1)[1]


def _unverified(timer):
    message = timer.sent[-1]
    return ("recheck asks committed; manager digest is unverified; "
            f"inspect request {_request(timer.root, message)} and message {message}")


@pytest.mark.parametrize(("screen", "box"), [
    (EMPTY, "is empty"),
    (_screen("compact-running-turn"), "is empty, and a turn is running"),
    (HELD, "holds text"),
    (_frame("typed text", above=("✻ Transmogrifying…",)), "holds text, and a turn is running"),
], ids=["gone", "gone, a turn runs", "held", "held under a turn"])
def test_a_submitted_digest_without_a_receipt_ends_the_run_well(timer, screen, box):
    timer.admit()
    status, said = timer.tick(screen=screen)
    message = timer.sent[-1]
    assert (status, said.splitlines()) == (0, [
        "recheck: 1 task(s) named in one manager digest; it was submitted and has no receipt yet, the manager's input"
        f" box {box}; request {_request(timer.root, message)}, message {message}"])
    assert len(timer.looks) == 1 and (timer.looks[0] / "bot.conf").is_file()


def test_a_held_box_that_has_outgrown_the_screen_fails_the_run(timer):
    """It reads as unknown to keepalive too, not as held, so no input_held would come: only the failed run tells."""
    timer.admit()
    status, said = timer.tick(screen=OUTGROWN)
    assert status == 5 and _unverified(timer) in said and len(timer.looks) == 1


@pytest.mark.parametrize("options", [{"screen": _screen("menu-option")}, {"readable": False}],
                         ids=["a menu", "the look fails"])
def test_a_submitted_digest_fails_the_run_where_the_look_cannot_name_the_box(timer, options):
    timer.admit()
    status, said = timer.tick(**options)
    assert status == 5 and _unverified(timer) in said and len(timer.looks) == 1


@pytest.mark.parametrize(("outcome", "screen"), [
    (NOTHING_TYPED, EMPTY), (CUT_OFF, EMPTY), (CUT_OFF, HELD), (NO_ENTER, HELD),
], ids=["nothing typed", "cut off, the box empty", "cut off, the box held", "Enter withheld, the box held"])
def test_a_digest_that_was_not_submitted_fails_the_run_whatever_the_box_shows(timer, outcome, screen):
    """The asks of an uncertain send wait for its receipt, so somebody has to hear of it."""
    timer.admit()
    status, said = timer.tick(outcome, screen)
    assert status == 5 and _unverified(timer) in said and timer.looks == []


def test_a_receipt_just_in_time_needs_no_look(timer):
    timer.admit()
    assert timer.tick(screen=OUTGROWN, received=WIRE) == (0, "recheck: 1 task(s) named in one manager digest\n")
    assert timer.looks == []


def test_a_digest_that_arrived_altered_fails_the_run(timer):
    timer.admit()
    status, said = timer.tick(received="sha256:" + "b" * 64)
    assert status == 5 and _unverified(timer) in said and timer.looks == []


@pytest.mark.parametrize("arrives", [True, False], ids=["a receipt after the look", "no receipt"])
def test_the_asks_rest_for_the_repeat_window_after_a_run_that_ended_well(timer, arrives):
    timer.admit()
    assert timer.tick()[0] == 0
    if arrives:
        timer.receipt()
    status, said = timer.tick()
    assert status == 0 and "recheck: 1 task(s) held by the 24h repeat window" in said and len(timer.sent) == 1


def test_a_run_without_a_task_that_is_due_sends_and_looks_at_nothing(timer):
    assert timer.tick() == (0, "recheck: no task is due\n")
    assert timer.sent == timer.looks == []


def test_by_hand_a_digest_without_a_receipt_still_fails_and_names_both_ids(timer, capsys):
    """Nobody but the timer takes the look's word: a person reads the request and the receipt."""
    timer.admit()
    timer.prepare()
    said = _recheck(capsys, timer.root, expected=5)
    message = timer.sent[-1]
    assert said["error"]["code"] == "notification_failed" and said["error"]["message"] == _unverified(timer)
    assert said["request_id"] == _request(timer.root, message) and said["data"]["message_id"] == message
    assert timer.looks == []


@pytest.fixture
def stopped(timer, monkeypatch):
    """The lead was stopped on purpose: the stop door's record, and no unit file in a home of this case's own."""
    home, folder = timer.root / "home", timer.root / "runtime/bots/manager"
    monkeypatch.setenv("HOME", str(home))
    record = stop_record.write_stop(folder, by="human:pat", reason="a quiet week", request_id="r-1")
    return SimpleNamespace(folder=folder, home=home, named={"since": record["stopped_at"], "by": "human:pat"},
                           words=f"recheck: the lead is stopped since {record['stopped_at']} by human:pat, so")


def _asks(root):
    with sqlite3.connect(db_file(root)) as conn:
        return conn.execute("SELECT COUNT(*) FROM communications WHERE message_class='task_request'").fetchone()[0]


def test_a_lead_stopped_on_purpose_is_asked_nothing_until_it_runs_again(timer, stopped):
    assert timer.tick(NOTHING_TYPED) == (0, "recheck: no task is due\n")
    for title in ("One", "Two"):
        timer.admit(title)
    for _round in range(2):
        assert timer.tick(NOTHING_TYPED) == (0, f"{stopped.words} nothing was sent; 2 task(s) are due and are named"
                                                " once it runs again\n")
    assert timer.sent == [] and _asks(timer.root) == 0
    stop_record.clear_stop(stopped.folder)  # what a start does
    assert timer.tick(received=WIRE) == (0, "recheck: 2 task(s) named in one manager digest\n")
    assert _asks(timer.root) == 2


@pytest.mark.parametrize("left", ["no record", "a record nobody can read", "a record beside an installed service"])
def test_a_lead_that_is_down_in_another_way_still_fails_the_run(timer, stopped, left):
    timer.admit()
    if left == "no record":
        stop_record.clear_stop(stopped.folder)
    elif left == "a record nobody can read":
        stop_record.record_path(stopped.folder).write_text("not json\n")
    else:
        _unit(stopped.home, tmux_socket_for_bot(stopped.folder))
    status, said = timer.tick(NOTHING_TYPED)
    assert status == 5 and _unverified(timer) in said and _asks(timer.root) == 1


def test_by_hand_and_in_a_preview_a_stopped_lead_is_named(timer, stopped, capsys):
    ids = {timer.admit(f"Review {number}") for number in range(9)}  # one more than a digest names
    before = _recheck(capsys, timer.root, dry_run=True)["data"]
    assert before["lead_stopped"] == stopped.named and set(before["task_ids"]) < ids and before["overflow"] == 1
    assert "Review" in before["digest"]
    argv = ["--root", str(timer.root), "task", "recheck", "--max-age-h", "0", "--request-id", str(uuid4())]
    assert main([*argv, "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{stopped.words} a run sends nothing; 9 task(s) are due and are named once it runs again",
        before["digest"]]
    request = str(uuid4())
    said = _recheck(capsys, timer.root, request)["data"]
    assert (said["lead_stopped"], said["task_ids"], said["overflow"], said["message_id"], said["notification"]) == (
        stopped.named, [], 9, None, "not_requested")
    again = _recheck(capsys, timer.root, request)["data"]
    assert (again["replayed"], again["task_ids"], again["lead_stopped"]) == (True, [], None)
    assert timer.sent == [] and _asks(timer.root) == 0
    stop_record.clear_stop(stopped.folder)
    timer.prepare(received=WIRE)
    named = _recheck(capsys, timer.root)["data"]
    assert named["lead_stopped"] is None and len(named["task_ids"]) == 8 and named["overflow"] == 1
