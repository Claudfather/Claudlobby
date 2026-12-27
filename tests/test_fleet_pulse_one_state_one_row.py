"""fleet-pulse names a bot's state once, and truly (#2081, #2704, #3502).

pane_stuck and activity_stuck both send a person towards a restart. They used to come beside a
row that rules a restart out, or for a bot that was only waiting at its prompt:

- a held input box drew pane_stuck beside input_held; so did a wait for a usage limit, and a
  pane that keepalive cannot read;
- a bot at its prompt with no data/.idle drew pane_stuck on every sweep, timed from the last
  change a sweep had seen, through every turn that began and ended in between;
- a bot with no session left drew activity_stuck beside the row that says why.

Drives the REAL sweep (one stub: tg-post.sh) against a throwaway plane, over live tmux sessions
whose panes do not change (the fleet of tests/test_keepalive_silent.py). In each scene the last
bot, z, is the control: the one the sweep must still name.
"""

from __future__ import annotations

import hashlib
import platform
import re
import time

import pytest

from tests.plane_fixtures import F
from tests.test_activity_stuck_no_turn import _age
from tests.test_fleet_pulse_events_plane import _await, needs_tmux
from tests.test_fleet_pulse_usage_limit import _events
from tests.test_keepalive_silent import HOUR, MIN, Fleet

pytestmark = needs_tmux

UNREADABLE = "Read the plan\nerror: pathspec did not match any file\n"
AT_PROMPT = "Done.\n\n> "
HELD = "Done.\n\n> please read the plan again\n"
FAINT = "Done.\n\n> \x1b[2m{}\x1b[0m"  # as Claude Code draws a hint in an empty box

# d's unit is down, c's fails its start over and over, and every other unit is up.
UNIT_STATES = """#!/bin/sh
case " $* " in
*com.t2862.d*) exit 3 ;;
*com.t2862.c*)
    case " $* " in *" is-active "*) exit 3 ;; esac
    printf 'ActiveState=activating\\nSubState=auto-restart\\nNRestarts=9\\n' ;;
esac
exit 0
"""


@pytest.fixture
def scene(tmp_path):
    f = Fleet(tmp_path)
    try:
        yield f
    finally:
        f.close()


def _static(f, name, text, *, tool_call, conf=""):
    """*name* is live, supervised and watched. Its pane shows *text*, which a sweep last saw change
    two hours ago, and its last tool call is *tool_call* seconds old."""
    f.bot(name, session=False, conf=conf)
    shown = f.root / f"{name}.pane"
    shown.write_text(text)
    text = re.sub(r"\x1b\[[0-9]*m", "", text)
    on = ("-L", f"t2862-{name}")
    r = f.tmux_cmd(*on, "new-session", "-d", "-x", "100", "-y", "30", "-s", name,
                   f"cat '{shown}'; exec sleep 3600")
    assert r.returncode == 0, r.stderr
    deadline = time.monotonic() + 15
    while (screen := f.tmux_cmd(*on, "capture-pane", "-p", "-t", f"={name}:").stdout.rstrip()) != text.rstrip():
        assert time.monotonic() < deadline, (name, screen)
        time.sleep(0.1)
    now = int(time.time())
    f.state.mkdir(parents=True, exist_ok=True)
    last_five = "\n".join(screen.split("\n")[-5:])
    (f.state / f"{F}.{name}.pane_hash").write_text(hashlib.md5(last_five.encode()).hexdigest())
    (f.state / f"{F}.{name}.pane_ts").write_text(str(now - 2 * HOUR))
    _age(f.data(name, ".last-tool-call"), now, tool_call)
    f.data(name, ".observed").touch()
    return now


def _swept(f, scratch_plane_env, control):
    """Sweeps once; z, the last bot, has drawn *control* when every row before it is in."""
    f.sweep(scratch_plane_env)
    assert _await(f.root, "SELECT COUNT(*) FROM events WHERE event = "
                  f"'{control}' AND subject_alias = 'bot:{F}/z'", 1) == 1


def _named(f, event):
    return [alias.rsplit("/", 1)[-1] for alias, _ in _events(f.root, event)
            if not alias.endswith("/roster-seed")]


def test_a_state_with_a_name_of_its_own_draws_no_pane_stuck_beside_it(scene, *, scratch_plane_env):
    """#2081. h's input box holds text; l waits for a usage limit that resets in an hour, which
    is no row at all; x is unreadable past its threshold. z's pane is as still, and nothing else
    names it."""
    now = _static(scene, "h", HELD, tool_call=20 * MIN)
    scene.data("h", ".held").write_text(f"{now - 10 * MIN}\n")
    _static(scene, "l", UNREADABLE, tool_call=20 * MIN)
    scene.data("l", ".limit").write_text(f"{now - 15 * MIN} {now + HOUR} limit -\nweekly limit\n11:59pm\n")
    _static(scene, "x", UNREADABLE, tool_call=20 * MIN, conf="OBSERVABILITY_PANE_UNKNOWN_THRESHOLD=600\n")
    scene.data("x", ".unknown").write_text(f"{now - 15 * MIN}\n")
    _static(scene, "z", UNREADABLE, tool_call=20 * MIN)
    _swept(scene, scratch_plane_env, "pane_stuck")
    assert _named(scene, "input_held") == ["h"]
    assert _named(scene, "pane_unknown") == ["x"]
    assert _named(scene, "usage_limit_held") == []
    assert _named(scene, "pane_stuck") == ["z"]


def test_a_bot_at_its_prompt_is_not_stuck_and_the_time_runs_from_its_last_activity(
    scene, *, scratch_plane_env
):
    """#3502. No bot here has an idle marker, and no sweep saw a pane change for two hours. p waits
    at an empty prompt. t called a tool 5 min ago, and e ended a turn 5 min ago that called none:
    both are under the 15 min this scene allows. z did nothing for 20 min, and that is the time
    its row gives."""
    conf = "OBSERVABILITY_PANE_STUCK_THRESHOLD=900\n"
    _static(scene, "p", AT_PROMPT, tool_call=20 * MIN, conf=conf)
    _static(scene, "t", UNREADABLE, tool_call=5 * MIN, conf=conf)
    now = _static(scene, "e", UNREADABLE, tool_call=20 * MIN, conf=conf)
    _age(scene.data("e", ".turn-ended"), now, 5 * MIN)
    now = _static(scene, "z", UNREADABLE, tool_call=20 * MIN, conf=conf)
    assert not list(scene.bots.glob("*/data/.idle"))
    _swept(scene, scratch_plane_env, "pane_stuck")
    assert _named(scene, "pane_stuck") == ["z"]
    row = next(detail["data"] for alias, detail in _events(scene.root, "pane_stuck") if alias.endswith("/z"))
    assert 20 * MIN <= row["elapsed_seconds"] < 30 * MIN, row
    assert (row["quiet_since_epoch"], row["unchanged_since_epoch"]) == (now - 20 * MIN, now - 2 * HOUR)


def test_a_suggestion_in_an_empty_box_is_rest_and_a_message_still_owed_is_not(scene, *, scratch_plane_env):
    """#3502. No bot here has an idle marker. s waits at an empty box in which Claude Code draws a
    suggestion that no list of ours holds. In z's box somebody typed those very words, and keepalive
    has not named that yet. q's box is empty too, but its hint says that messages wait in the queue.
    Of two sweeps, the first notes each screen as it reads it, so the second judges all three."""
    _static(scene, "q", FAINT.format("Press up to edit queued messages"), tool_call=20 * MIN)
    _static(scene, "s", FAINT.format("run the tests again"), tool_call=20 * MIN)
    _static(scene, "z", "Done.\n\n> run the tests again", tool_call=20 * MIN)
    scene.sweep(scratch_plane_env)
    before = str(int(time.time()) - 2 * HOUR)
    for name in "qsz":
        (scene.state / f"{F}.{name}.pane_ts").write_text(before)
    scene.sweep(scratch_plane_env)
    # z is the last bot, and each sweep names it: with its second row in, every row before it is.
    assert _await(scene.root, "SELECT COUNT(*) FROM events WHERE event = 'pane_stuck' "
                  f"AND subject_alias = 'bot:{F}/z'", 2) == 2
    # Each screen read as it did in the first sweep, so each of the three was judged.
    assert {(scene.state / f"{F}.{name}.pane_ts").read_text() for name in "qsz"} == {before}
    assert set(_named(scene, "pane_stuck")) == {"q", "z"}


def test_a_bot_with_no_session_draws_only_the_row_that_says_why(scene, *, scratch_plane_env):
    """#2704. keepalive watched each of them a moment ago, in the middle of a turn that had called
    no tool for two hours; h's input box held text then. u's unit is gone, d's is down, c's fails its
    starts, h's and m's are up, and none has a session left: one cause, one row. z's unit is gone
    too, and its session is alive: it can hang."""
    down = ["u", "d", "h", "m"]
    if platform.system() == "Linux":  # launchd shows no crash loop to the sweep
        down.append("c")
    for tool in ("systemctl", "launchctl"):
        (scene.bin / tool).write_text(UNIT_STATES)
    for name in (*down, "z"):
        scene.bot(name, unit=name in "dchm", session=name == "z")
        _age(scene.data(name, ".last-tool-call"), int(time.time()), 2 * HOUR)
        scene.data(name, ".observed").touch()
    scene.data("h", ".held").write_text(f"{int(time.time()) - 10 * MIN}\n")
    _swept(scene, scratch_plane_env, "activity_stuck")
    assert _named(scene, "input_held") == []
    assert _named(scene, "unit_missing") == ["u", "z"]
    assert _named(scene, "service_down") == ["d"]
    assert _named(scene, "session_missing") == ["h", "m"]
    assert _named(scene, "crash_loop") == ["c"] * ("c" in down)
    assert _named(scene, "activity_stuck") == ["z"]
