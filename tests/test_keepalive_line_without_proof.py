"""A request made with --carry-on gets its one line also when no proof of the compaction came.

That is so 10 minutes after a /compact that wrote no boundary row, and when the request ran out before
/compact was typed. The real keepalive.sh runs with the real compact-guard.py and compaction-slot.py, in
the rig that tests the compaction. Each tick is a new keepalive.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from claudlobby import leave_alone
from tests.test_keepalive_compact import LINE, Rig, _carry_rows, _compacted, _iso, _no_error, _sent, _waits

UNPROVEN = ("No proof of your compaction came. Carry on with your open work, "
            "and ask for it again if your context is still too big.")


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def _typed(rig) -> list[str]:
    """What was typed besides /compact."""
    return [key.removeprefix("TEXT ") for key in rig.keys() if key.startswith("TEXT ") and key != "TEXT /compact"]


def _older(path, seconds: int) -> None:
    """The file's first field is a time: move it back."""
    first, rest = path.read_text().split("\t", 1)
    path.write_text(f"{int(first) - seconds}\t{rest}")


def _unproven(rig, *, pane: str = "idle-before-turn", **more) -> None:
    """A request, its /compact and the tick that ends the wait for the proof. No turn ran since. The pane
    then shows `pane`; a line submitted there starts a turn."""
    rig.markers(turn_ended=rig.now - 700, turn_input=rig.now - 760)
    rig.request(**more)
    rig.tick()
    assert rig.keys() == ["TEXT /compact", "KEY Enter"]
    rig.show(pane, on_submit="running-turn")
    _older(rig.data / ".compact-sent", 601)
    rig.tick()
    assert len(rig.rows("compaction_not_proven")) == 1 and rig.slot()["state"] == "free"


def _expired(rig, *, pane: str = "idle-before-turn", **more) -> None:
    """A request that ran out before /compact was typed, and the tick that ends it."""
    rig.request(ago=7200, **more)
    rig.show(pane, on_submit="running-turn")
    rig.tick()
    [row] = rig.rows("compaction_skipped")
    assert (row["data"]["reason"], row["data"]["request"]) == ("request_expired", "dropped") and not rig.pending()


def _nothing_more(rig) -> None:
    """Idle again, and no marker says that a turn ran: no second line, no second /compact, no note left."""
    keys = rig.keys()
    rig.show("idle-before-turn")
    rig.tick()
    assert rig.keys() == keys and list(rig.data.glob(".compact-carry-on*")) == []


# --- no proof came ----------------------------------------------------------------

def test_a_request_with_carry_on_gets_one_line_when_no_proof_came(rig):
    _unproven(rig, carry_on=True)
    assert _typed(rig) == []
    rig.tick()
    assert rig.keys() == ["TEXT /compact", "KEY Enter", f"TEXT {UNPROVEN}", "KEY Enter"]
    [row] = rig.rows("compaction_carry_on_sent")
    assert (row["data"]["request_id"], row["data"]["by"]) == ("req-1", "bot:kfleet/b1")
    _nothing_more(rig)
    assert _carry_rows(rig) == [("sent", None)] and _no_error(rig)


@pytest.mark.parametrize("field", [{}, {"carry_on": False}, {"carry_on": "true"}], ids=["absent", "false", "text"])
def test_a_request_without_carry_on_gets_no_line_when_no_proof_came(rig, field):
    _unproven(rig, **field)
    rig.tick()
    assert _typed(rig) == [] and _carry_rows(rig) == [] and _sent(rig.keys()) == 1


def _marked(rig, **lines: str) -> None:
    """What the turn hooks write after the /compact, by the marker's name, long enough ago for a next look."""
    for name, line in lines.items():
        path = rig.data / f".{name.replace('_', '-')}"
        path.write_text(line)
        os.utime(path, (time.time() - 100,) * 2)


@pytest.mark.parametrize("lines", [
    {"turn_open": ""}, {"turn_input": "UserPromptSubmit\n"}, {"turn_ended": "Stop\n"},
    {"turn_input": "UserPromptSubmit\n", "turn_ended": "StopFailure server_error\n"},
    {"turn_ended": "StopFailure server_error\n", "turn_open": ""},
], ids=["runs", "began", "ended", "ended-on-an-error", "runs-after-an-error"])
def test_a_turn_since_the_compact_that_was_not_proven_needs_no_line(rig, lines):
    _unproven(rig, carry_on=True)
    _marked(rig, **lines)
    rig.tick()
    assert _typed(rig) == [] and _carry_rows(rig) == [("skipped", "turn_since_compaction")]


@pytest.mark.parametrize("error", ["server_error", "unknown"])
def test_a_compaction_that_ended_on_an_error_is_no_turn(rig, error):
    """It writes the marker of a turn's end, and no prompt came before it."""
    _unproven(rig, carry_on=True)
    _marked(rig, turn_ended=f"StopFailure {error}\n")
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)] and _no_error(rig)


def test_a_turn_that_ended_on_an_error_after_a_proof_still_needs_no_line(rig):
    _compacted(rig, carry_on=True)
    _marked(rig, turn_ended="StopFailure server_error\n")
    os.utime(rig.data / ".turn-ended")
    rig.tick()
    assert _typed(rig) == [] and _carry_rows(rig) == [("skipped", "turn_since_compaction")]


def test_a_proof_that_came_late_but_before_the_line_gives_the_words_of_a_proof(rig):
    _unproven(rig, carry_on=True)
    rig.boundary(time.time() - 5)
    rig.tick()
    assert _typed(rig) == [LINE] and _carry_rows(rig) == [("sent", None)]


def test_a_proof_that_comes_after_the_line_changes_nothing(rig):
    _unproven(rig, carry_on=True)
    rig.tick()
    assert _typed(rig) == [UNPROVEN]
    rig.boundary(time.time() + 1)
    _nothing_more(rig)
    assert rig.rows("compaction_proven") == [] and _carry_rows(rig) == [("sent", None)]


@pytest.mark.parametrize("pane", ["held-box", "question-menu"])
def test_the_line_without_a_proof_waits_for_a_ready_pane(rig, pane):
    _unproven(rig, pane=pane, carry_on=True)
    rig.tick()
    assert _typed(rig) == [] and _carry_rows(rig) == [] and (rig.data / ".compact-carry-on").exists()
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)] and _no_error(rig)


def test_the_line_without_a_proof_ends_when_the_pane_is_not_ready_for_10_minutes(rig):
    _unproven(rig, pane="held-box", carry_on=True)
    _older(rig.data / ".compact-carry-on", 601)
    rig.tick()
    assert _typed(rig) == [] and _carry_rows(rig) == [("failed", "not_ready")]
    _nothing_more(rig)


@pytest.mark.parametrize("fault, reason", [("fail", "send_failed"), ("drop", "not_submitted")])
def test_a_line_without_a_proof_that_the_pane_did_not_take_is_not_repeated(rig, fault, reason):
    (rig.stub_dir / "fault").write_text(f"{fault} {UNPROVEN}")
    _unproven(rig, carry_on=True)
    rig.env["PANE_SEND_SHOWN_TICKS"] = "3"
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("failed", reason)]
    (rig.stub_dir / "fault").write_text("")
    _nothing_more(rig)


def test_a_bot_left_alone_since_its_compact_gets_the_line_too(rig):
    _unproven(rig, carry_on=True)
    leave_alone.leave(rig.bot, by="operator", reason="a look", seconds=4 * 3600)
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)]


# --- the request ran out before /compact was typed ----------------------------------

def test_a_request_with_carry_on_that_expired_gets_one_line_and_no_compact(rig):
    _expired(rig, carry_on=True)
    assert rig.keys() == [f"TEXT {UNPROVEN}", "KEY Enter"]
    [row] = rig.rows("compaction_carry_on_sent")
    assert (row["data"]["request_id"], row["data"]["by"]) == ("req-1", "bot:kfleet/b1")
    _nothing_more(rig)
    assert _carry_rows(rig) == [("sent", None)] and _no_error(rig)


@pytest.mark.parametrize("field", [{}, {"carry_on": False}, {"carry_on": "true"}], ids=["absent", "false", "text"])
def test_a_request_without_carry_on_that_expired_gets_no_line(rig, field):
    _expired(rig, **field)
    rig.tick()
    assert rig.keys() == [] and _carry_rows(rig) == []


def test_the_line_of_an_expired_request_waits_for_the_end_of_a_running_turn(rig):
    """However long the turn runs: the bot does not know that its request is over."""
    (rig.data / ".turn-open").touch()
    _expired(rig, pane="running-turn", carry_on=True)
    assert rig.keys() == [] and _waits(rig, "turn_open")
    _older(rig.data / ".compact-carry-on", 3600)
    rig.tick()
    assert rig.keys() == [] and _carry_rows(rig) == []
    (rig.data / ".turn-open").unlink()
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)] and _no_error(rig)


def test_the_line_of_an_expired_request_waits_for_a_ready_pane(rig):
    _expired(rig, pane="held-box", carry_on=True)
    assert rig.keys() == [] and _carry_rows(rig) == []
    rig.show("idle-before-turn", on_submit="running-turn")
    rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)]


@pytest.mark.parametrize("since, reason", [("a-compaction", "compacted_since_request"),
                                           ("a-new-session", "new_session_since_request")])
def test_an_expired_request_gets_no_line_after(rig, since, reason):
    if since == "a-compaction":
        rig.boundary(rig.now - 300)
    else:
        (rig.transcripts / "s2.jsonl").write_text(json.dumps(
            {"type": "user", "entrypoint": "cli", "timestamp": _iso(rig.now - 300), "message": {}}) + "\n")
    _expired(rig, carry_on=True)
    assert rig.keys() == [] and _carry_rows(rig) == [("skipped", reason)]
    _nothing_more(rig)


def test_a_bot_that_asked_again_gets_no_line_for_its_expired_request(rig):
    (rig.data / ".turn-open").touch()
    _expired(rig, pane="running-turn", carry_on=True)
    rig.request(request_id="req-2", carry_on=True)
    rig.tick()
    assert rig.keys() == [] and _carry_rows(rig) == [("skipped", "asked_again")] and rig.pending()
    (rig.data / ".turn-open").unlink()
    rig.show("idle-before-turn")
    rig.tick()
    assert rig.keys() == ["TEXT /compact", "KEY Enter"]


def test_a_bot_left_alone_is_told_until_when_after_its_request_expired(rig):
    note = leave_alone.leave(rig.bot, by="operator", reason="a look", seconds=4 * 3600)
    _expired(rig, carry_on=True)
    assert _typed(rig) == [
        f"Your compaction was not done: you are left alone until {note.end}. Carry on with your open work."]
    assert _carry_rows(rig) == [("sent", None)]


# --- a bot whose name is not its ID ---------------------------------------------------

@pytest.mark.parametrize("ended", [_unproven, _expired], ids=["no-proof", "expired"])
def test_a_bot_whose_name_is_not_its_id_gets_the_line(rig, ended):
    rig.conf.update(BOT_NAME="Nova", BOT_ID="b1")
    ended(rig, carry_on=True)
    if ended is _unproven:
        rig.tick()
    assert _typed(rig) == [UNPROVEN] and _carry_rows(rig) == [("sent", None)]
