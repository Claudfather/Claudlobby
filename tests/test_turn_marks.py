"""Which bots are in the middle of a step (claudlobby/turn_marks.py)."""

import os
from pathlib import Path
import subprocess

import pytest

from claudlobby.turn_marks import step

HOOK = Path(__file__).resolve().parents[1] / "claudlobby/_runtime_scripts/turn-marker.sh"


@pytest.mark.parametrize("marks, says", [
    ({}, "cant_tell"),
    ({".turn-open": 1}, "running"),
    ({".turn-open": 1, ".turn-ended": 9}, "running"),
    ({".turn-ended": 5}, "none"),
    ({".turn-input": 3, ".last-tool-call": 4, ".turn-ended": 5}, "none"),
    ({".turn-input": 3, ".last-tool-call": 5, ".turn-ended": 5}, "none"),
    ({".turn-input": 6, ".turn-ended": 5}, "cant_tell"),       # cut off, or just begun
    ({".last-tool-call": 6, ".turn-ended": 5}, "cant_tell"),
    ({".turn-input": 3}, "cant_tell"),
], ids=["no-marks", "open", "open-after-an-end", "ended", "ended-last", "same-instant", "input-later", "tool-later",
        "never-ended"])
def test_none_needs_a_turn_known_to_have_ended_last(tmp_path, marks, says):
    data = tmp_path / "data"
    data.mkdir()
    for name, when in marks.items():
        (data / name).touch()
        os.utime(data / name, (when, when))
    assert step(tmp_path) == says


def test_marks_that_cannot_be_looked_at_are_not_an_answer(tmp_path):
    assert step(tmp_path / "gone") == "cant_tell"
    (tmp_path / "data").write_text("a file where the folder should be")
    assert step(tmp_path) == "cant_tell"


def test_the_bots_own_hook_opens_and_ends_a_step(tmp_path):
    """The real hook, so a renamed mark cannot leave the read answering from nothing."""
    (tmp_path / "data").mkdir()
    for event, says in (("UserPromptSubmit", "running"), ("Stop", "none"), ("UserPromptSubmit", "running"),
                        ("StopFailure", "none")):
        subprocess.run(["bash", str(HOOK)], input=f'{{"hook_event_name": "{event}"}}', text=True, check=True,
                       env={"PATH": os.environ["PATH"], "BOT_DIR": str(tmp_path)})
        assert step(tmp_path) == says, event
