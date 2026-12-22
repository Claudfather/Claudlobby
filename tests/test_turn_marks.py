"""Which bots are in the middle of a step (claudlobby/turn_marks.py)."""

import os
from pathlib import Path
import subprocess

import pytest

from claudlobby.turn_marks import shows_no_turn, step, turn_marks

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "claudlobby/_runtime_scripts"
SCREENS = REPO / "tests/fixtures/pane-states"


@pytest.mark.parametrize("marks, says", [
    ({}, "cant_tell"),
    ({".turn-open": 1}, "running"),
    ({".turn-open": 1, ".turn-ended": 9}, "running"),
    ({".turn-ended": 5}, "none"),
    ({".turn-input": 3, ".last-tool-call": 5, ".turn-ended": 5}, "none"),
    ({".turn-input": 6, ".turn-ended": 5}, "cant_tell"),       # cut off, or just begun
    ({".last-tool-call": 6, ".turn-ended": 5}, "cant_tell"),
    ({".turn-input": 3}, "cant_tell"),
], ids=["no-marks", "open", "open-after-an-end", "ended", "ended-last", "input-later", "tool-later", "never-ended"])
def test_the_marks_need_a_turn_that_ended_last(tmp_path, marks, says):
    data = tmp_path / "data"
    data.mkdir()
    for name, when in marks.items():
        (data / name).touch()
        os.utime(data / name, (when, when))
    assert turn_marks(tmp_path) == (says, 5 if says == "none" else 0)


def test_marks_that_cannot_be_looked_at_are_not_an_answer(tmp_path):
    assert turn_marks(tmp_path / "gone")[0] == "cant_tell"
    (tmp_path / "data").write_text("a file where the folder should be")
    assert turn_marks(tmp_path)[0] == "cant_tell"


def test_the_bots_own_hooks_leave_the_marks(tmp_path):
    """The real hooks, so a renamed mark cannot leave the read answering from nothing."""
    (tmp_path / "data").mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "BOT_DIR": str(tmp_path)}
    for hook, event, says in (("turn-marker", "UserPromptSubmit", "running"), ("turn-marker", "Stop", "none"),
                              ("bot-vitals", "PreToolUse", "running"), ("turn-marker", "StopFailure", "none")):
        subprocess.run(["bash", str(SCRIPTS / f"{hook}.sh")], input=f'{{"hook_event_name": "{event}"}}', text=True,
                       check=True, env=env)
        assert turn_marks(tmp_path)[0] == says, event


CALM = {"status": "up", "lines": "> ", "captured_ago_s": 1.0}


@pytest.mark.parametrize("marks, pane, says", [
    (("none", 90), CALM, "none"),
    (("none", 99), CALM, "cant_tell"),                                       # seen before the step ended
    (("none", 90), {**CALM, "lines": "✽ Thinking…\n> "}, "cant_tell"),        # a turn the marks missed
    (("none", 90), {**CALM, "lines": "starting"}, "cant_tell"),
    (("none", 90), {**CALM, "status": "down"}, "cant_tell"),                 # also how a failed look reads
    (("none", 90), {**CALM, "status": "sampling", "captured_ago_s": None}, "cant_tell"),
    (("none", 90), {}, "cant_tell"),
    (("running", 0), CALM, "running"),
    (("cant_tell", 0), CALM, "cant_tell"),
])
def test_none_needs_the_marks_and_a_later_screen(marks, pane, says):
    assert step(marks, pane, now=100) == says


def test_no_screen_the_scripts_call_busy_shows_no_turn():
    """lib-common.sh's pane_is_busy is the home of the busy signs: this reader may miss none of them."""
    asked = subprocess.run(["bash", "-c", f'. "{SCRIPTS}/lib-common.sh"; for f in "$@"; do '
                            'if pane_is_busy "$(cat "$f")"; then echo "$f"; fi; done', "-",
                            *map(str, sorted(SCREENS.glob("*.txt")))], capture_output=True, text=True, check=True)
    busy = {Path(line).name for line in asked.stdout.splitlines()}
    assert {"thinking-turn.txt", "hooks-running-turn.txt", "compact-compacting.txt"} <= busy
    calm = {path.name for path in SCREENS.glob("*.txt") if shows_no_turn(path.read_text())}
    assert not busy & calm
    assert {"idle-prompt.txt", "idle-chevron.txt", "signed-out-idle.txt"} <= calm
    assert not {"verb-no-esc.txt", "unknown-blank.txt", "input-queued-hint.txt"} & calm
    assert not shows_no_turn("\x1b[2mesc \x1b[1mto interrupt\x1b[0m\n❯ ")     # the live poll keeps the colours
