"""Which bots are in the middle of a step (claudlobby/turn_marks.py)."""

import asyncio
import os
from pathlib import Path
import subprocess
import time

import pytest

from claudlobby.plane.sampler import THUMB_LINES, PaneSample, PaneSampler
from claudlobby.turn_marks import shows_no_turn, step, still_starting, turn_marks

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


@pytest.mark.parametrize("marks, came", [
    ({".turn-input": 6, ".turn-ended": 5}, 6),
    ({".turn-input": 6, ".turn-ended": 5, ".last-tool-call": 8}, 6),
    ({".turn-input": 6}, 6),                                      # its first step ever
    ({".turn-input": 4, ".turn-ended": 5}, 0),                    # queued behind the last one, or begun by itself
    ({".turn-ended": 5}, 0),
    ({".turn-input": 6, ".turn-ended": 5, ".spawn": 3, ".last-no-turn": 4}, 6),
    ({".turn-input": 6, ".turn-ended": 5, ".last-no-turn": 7}, 0),  # that turn was cancelled, and this one began by itself
    ({".turn-input": 6, ".turn-ended": 5, ".spawn": 7}, 0),       # cut off by a restart
])
def test_an_open_turn_says_when_input_last_reached_it(tmp_path, marks, came):
    data = tmp_path / "data"
    data.mkdir()
    for name, when in {".turn-open": 1, **marks}.items():
        (data / name).touch()
        os.utime(data / name, (when, when))
    assert turn_marks(tmp_path) == ("running", came)


@pytest.mark.parametrize("name", [".turn-input", ".turn-ended", ".last-no-turn", ".spawn"])
def test_an_open_turn_stays_one_when_nobody_can_say_what_reached_it(tmp_path, name):
    data = tmp_path / "data"
    data.mkdir()
    for each in (".turn-open", ".turn-input"):
        (data / each).touch()
    (data / name).unlink(missing_ok=True)
    (data / name).symlink_to(name)  # goes round in a circle: a look at it fails
    assert turn_marks(tmp_path) == ("running", 0)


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


CALM = {"status": "up", "captured_ago_s": 1.0, "no_turn": True}


@pytest.mark.parametrize("marks, pane, says", [
    (("none", 90), CALM, "none"),
    (("none", 99), CALM, "cant_tell"),                                   # seen before the step ended
    (("none", 90), {**CALM, "no_turn": False}, "cant_tell"),              # a turn the marks missed
    (("none", 90), {**CALM, "status": "down"}, "cant_tell"),
    (("none", 90), {"status": "sampling", "captured_ago_s": None, "no_turn": False}, "cant_tell"),
    (("none", 90), {}, "cant_tell"),
    (("running", 0), CALM, "running"),
    (("running", 0), {**CALM, "status": "down"}, "cant_tell"),           # crashed in a step
    (("cant_tell", 0), CALM, "cant_tell"),
])
def test_none_needs_the_marks_and_a_later_screen(marks, pane, says):
    assert step(marks, pane, now=100) == says


def test_only_an_empty_box_shows_no_turn():
    """Every real screen we hold: the calm ones by name, and none that lib-common.sh's pane_is_busy calls busy."""
    calm = {path.stem for path in SCREENS.glob("*.txt") if shows_no_turn(path.read_text())}
    assert calm == {
        "compact-compacted-idle", "compact-delivery-a-idle", "compact-idle-before-turn",
        "compact-turn-end-b-idle", "idle-placeholder", "idle-resend-placeholder", "input-clean-submit",
        "input-placeholder-hint", "signed-out-idle", "usage-limit-held", "usage-limit-menu-closed",
        "usage-limit-native-armed", "usage-limit-press-to-continue", "usage-limit-resumed"}
    asked = subprocess.run(["bash", "-c", f'. "{SCRIPTS}/lib-common.sh"; for f in "$@"; do '
                            'if pane_is_busy "$(cat "$f")"; then echo "$f"; fi; done', "-",
                            *map(str, sorted(SCREENS.glob("*.txt")))], capture_output=True, text=True, check=True)
    busy = {Path(line).stem for line in asked.stdout.splitlines()}
    assert {"thinking-turn", "hooks-running-turn", "compact-compacting"} <= busy
    assert not busy & calm


@pytest.mark.parametrize("above, box, calm", [
    ("", "❯ ", True),
    ("\x1b[2m● Done.\x1b[0m\n", "\x1b[1m❯\x1b[0m\xa0", True),               # the live poll keeps the colours
    ("❯ an older message\n● Done.\n", "❯ ", True),
    ("✻ Working…\n" + "  ☐ a task\n" * 12, "❯ ", False),                    # above the last ten lines
    ("● Compacting conversation… (0s)\n", "❯ ", False),
    ("✻ fixing the parser (step 2)… (3s · 1k tokens)\n", "❯ ", False),
    ("✻ Émettant… (3s)\n", "❯ ", False),
    ("* Thinking…\n", "❯ ", False),
    ("     │ a rule for (/a/path/that/the/screen/cuts/off/he\n     │ re/and/goes/on/**) under a …\n\n"
     "● Review filed.\n\n✻ Cooked for 40s · done 10:46 PM\n", "❯ ", True),   # a cut-off tool message
    ("  ├ the first of the files…\n  ⎿  Read the hours and the…\n▎ a quoted line…\n", "❯ ", True),
    ("│ the footer, and the…\n✻ Working…\n", "❯ ", False),                 # with a turn under it
    ("● Running 2 agents…\n  │ ⎿  Initializing…\n", "❯ ", False),
    ("│ the footer, and the…\n", "❯ half a mess", False),
    ("", "❯ half a mess", False),
    ("", "❯ Press up to edit queued messages", False),
    ("❯ \n────\n", "❯ 1. Yes\n  2. No", False),
])
def test_the_box_is_the_last_prompt_and_the_whole_screen_counts(above, box, calm):
    assert shows_no_turn(f"{above}────\n{box}\n────\n  ? for shortcuts\n") is calm


def test_a_stalled_poll_shows_nothing_about_now(tmp_path):
    poll = PaneSampler(tmp_path, tmux="tmux")
    poll._panes = [{"fleet": "f", "bot": bot, "socket": bot} for bot in ("fresh", "old", "gone", "busy")]
    now = time.monotonic()
    poll._samples = {("f", "fresh"): PaneSample(True, "", now, True), ("f", "old"): PaneSample(True, "", now - 60, True),
                     ("f", "gone"): PaneSample(False, "", now, True), ("f", "busy"): PaneSample(True, "", now, False)}
    assert [pane["bot"] for pane in poll.snapshot()["panes"] if pane["no_turn"]] == ["fresh"]


def test_the_live_poll_judges_the_whole_screen_not_the_lines_it_keeps(tmp_path):
    tmux, screen = tmp_path / "tmux", tmp_path / "screen"
    tmux.write_text(f'#!/bin/sh\ncat "{screen}"\n')
    tmux.chmod(0o755)
    poll = PaneSampler(tmp_path, tmux=str(tmux))
    poll._panes = [pane] = [{"fleet": "f", "bot": "b", "socket": "s"}]
    for first, calm in (("✻ Working…", False), ("● Done.", True)):
        screen.write_text(first + "\n" + "  ☐ a task\n" * THUMB_LINES + "────\n❯ \n────\n")
        asyncio.run(poll._capture(pane, THUMB_LINES))
        (seen,) = poll.snapshot()["panes"]
        assert first not in seen["lines"] and seen["no_turn"] is calm


def test_a_look_counts_from_when_it_began(tmp_path):
    """A slow look can show the screen as it was before the step ended, so its age includes the wait."""
    tmux = tmp_path / "tmux"
    tmux.write_text("#!/bin/sh\nsleep 0.3\n")
    tmux.chmod(0o755)
    poll = PaneSampler(tmp_path, tmux=str(tmux))
    poll._panes = [pane] = [{"fleet": "f", "bot": "b", "socket": "s"}]
    asyncio.run(poll._capture(pane, THUMB_LINES))
    assert poll.snapshot()["panes"][0]["captured_ago_s"] >= 0.3


@pytest.mark.parametrize("runs, minutes, starting", [
    (True, 0, True), (True, 59, True), (True, 61, False), (True, -5, False), (False, 0, False),
], ids=["just-written", "under-an-hour", "over-an-hour", "from-the-future", "its-process-ended"])
def test_a_start_counts_while_its_process_runs_and_for_an_hour_at_most(tmp_path, runs, minutes, starting):
    """A start that was cut off leaves its mark, and another process can have its ID later. The look changes
    nothing about the mark: the next start reads from it that the one before was cut off."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    mark = tmp_path / "state/pane-send/socket--worker.starting"
    mark.parent.mkdir(parents=True)
    mark.write_text(f"{os.getpid() if runs else ended.pid}\n")
    if minutes:
        when = time.time() - minutes * 60
        os.utime(mark, (when, when))
    before = (mark.read_bytes(), mark.stat().st_mtime_ns)
    assert still_starting(tmp_path, "socket", "worker") is starting
    assert (mark.read_bytes(), mark.stat().st_mtime_ns) == before


@pytest.mark.parametrize("holds", [None, "", "not a number\n"], ids=["no-mark", "empty", "no-process-id"])
def test_a_mark_that_names_no_process_is_no_start(tmp_path, holds):
    """A power cut can leave the file empty."""
    if holds is not None:
        (tmp_path / "state/pane-send").mkdir(parents=True)
        (tmp_path / "state/pane-send/socket--worker.starting").write_text(holds)
    assert still_starting(tmp_path, "socket", "worker") is False
