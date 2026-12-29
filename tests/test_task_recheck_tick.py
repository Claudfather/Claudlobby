"""The timer of the task recheck: what its look at the manager's input box says after a send, and how a run ends."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import subprocess

import pytest

from claudlobby import message_transport
from tests.package_fixtures import source_package
from tests.test_message_enter_repair import TAIL, _frame

REPO = Path(__file__).resolve().parents[1]
SCREENS = REPO / "tests/fixtures/pane-states"
CAPTURE = 'pane=$(pane_capture "$2" "=$3:" 2>/dev/null)'

# A box whose first row is blank, and one that has outgrown the screen: neither its prompt line nor its rule is in view.
BLANK_FIRST_ROW = _frame("", "a second row of text")
OUTGROWN = "\n".join(f"  row {number} of a long text" for number in range(12)) + "\n"


def _on_a_screen(frame, *, readable=True):
    """The look's real script, with only the capture replaced by a made-up or recorded screen."""
    def runner(command, *, env, **_):
        script = command[4].replace(CAPTURE, "pane=$FRAME" if readable else "pane=$(false)")
        assert script != command[4]
        return subprocess.run([*command[:4], script, *command[5:]], env={**env, "FRAME": frame}, capture_output=True)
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
