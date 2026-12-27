"""A bot that waits at an input box with only a suggestion in it is idle to keepalive.

Claude Code draws a suggestion, faint, in an empty box. keepalive read such a box as UNKNOWN,
so a bot at rest raised pane_unknown. It is IDLE now, once the turn markers say that the last
turn has ended: a turn that hangs behind such a box keeps its data/.turn-open and stays UNKNOWN.

IDLE is also the verdict that types, and an Enter in such a box can send the suggestion. So
keepalive types nothing there: a waiting reload and the recovery prompt keep their markers until
the box is bare. Each test drives the REAL keepalive.sh tick against a REAL tmux whose one pane
shows what is typed into its box, as Claude Code does, and logs every byte it is sent.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.test_keepalive_compact import Rig as CompactRig
from tests.test_keepalive_later_press import EMPTY, NBSP, Rig as TmuxRig, frame
from tests.test_work_resume import PROMPT

WORDS = "run the tests"
RELOAD = "/reload-plugins"
AT_WORK = "✻ Cogitating… (12s · esc to interrupt)"
BARE = f"❯{NBSP}\n"


def suggestion(words: str) -> str:
    """As Claude Code draws it: the cursor on the first character, the rest faint."""
    return f"\x1b[7m{words[0]}\x1b[0;2m{words[1:]}\x1b[0m"


class Rig(TmuxRig):
    def _drawn(self, text: str) -> None:
        super()._drawn(re.sub(r"\x1b\[[0-9;]*m", "", text))

    def log(self) -> str:
        return (self.bot / "keepalive.log").read_text(encoding="utf-8")

    def verdict(self) -> str:
        """The newest tick's verdict, as its log names it."""
        states = ("BUSY", "HELD", "IDLE", "LIMIT", "UNKNOWN")
        return [word for word in (line.split()[1] for line in self.log().splitlines()) if word in states][-1]

    def stamp(self, name: str, ago: int) -> None:
        at = time.time() - ago
        (self.data / name).touch()
        os.utime(self.data / name, (at, at))


@pytest.fixture
def rig(tmp_path):
    tmux = shutil.which("tmux")
    assert tmux, "a faint suggestion is read from a real tmux"
    with TemporaryDirectory(prefix="kas-", dir="/tmp") as sockets:
        r = Rig(tmp_path, tmux, Path(sockets))
        try:
            r.start()
            yield r
        finally:
            r.stop()


def test_a_box_with_only_a_suggestion_is_idle_once_the_turn_has_ended(rig):
    (rig.data / ".unknown").write_text("1\n")
    rig.draw(frame(suggestion(WORDS)))
    rig.tick()
    assert rig.verdict() == "IDLE" and "suggestion" in rig.log()
    assert (rig.data / ".idle").exists() and (rig.data / ".last-no-turn").exists()
    assert not (rig.data / ".unknown").exists()
    assert rig.sent() == b"" and rig.rows("script_error") == []


def _open_turn(rig: Rig) -> None:
    (rig.data / ".turn-open").touch()


def _open_turn_link(rig: Rig) -> None:
    (rig.data / ".turn-open").symlink_to(rig.data / "gone")


def _open_turn_unreadable(rig: Rig) -> None:
    (rig.data / ".turn-open").touch(mode=0)


def _no_ended_turn(rig: Rig) -> None:
    (rig.data / ".turn-ended").unlink()


def _ended_turn_unreadable(rig: Rig) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    (rig.data / ".turn-ended").chmod(0)


def _ended_turn_a_folder(rig: Rig) -> None:
    (rig.data / ".turn-ended").unlink()
    (rig.data / ".turn-ended").mkdir()


def _cut_off_since(rig: Rig) -> None:
    """A restart cut off the turn after the one that ended, and no turn has ended since."""
    rig.stamp(".turn-ended", 60)
    rig.stamp(".interrupted", 30)


def _refused_sign_in(rig: Rig) -> None:
    (rig.data / ".signed-out").touch()


@pytest.mark.parametrize("mark", [
    _open_turn, _open_turn_link, _open_turn_unreadable, _no_ended_turn, _ended_turn_unreadable,
    _ended_turn_a_folder, _cut_off_since, _refused_sign_in,
])
def test_a_suggestion_is_no_rest_without_word_that_the_last_turn_has_ended(rig, mark):
    """A turn that hangs behind the box is one of these: data/.unknown, which pane_unknown reads, names it."""
    mark(rig)
    rig.draw(frame(suggestion(WORDS)))
    rig.tick()
    assert rig.verdict() == "UNKNOWN" and (rig.data / ".unknown").exists()
    assert not (rig.data / ".idle").exists() and not (rig.data / ".last-no-turn").exists()
    assert rig.sent() == b""


@pytest.mark.parametrize("screen", [
    frame(suggestion("Press up to edit queued messages")),
    frame(suggestion("Resend your message to try again")),
    frame(suggestion("Send a message to try again")),
    # A running turn whose activity line stands above the last ten lines.
    frame(suggestion(WORDS), above=(AT_WORK, *(f"  ☐ step {n}" for n in range(12)))),
], ids=["queued", "resend", "send-again", "turn-above"])
def test_a_box_that_waits_for_something_is_not_at_rest(rig, screen):
    rig.draw(screen)
    rig.tick()
    assert rig.verdict() == "UNKNOWN" and not (rig.data / ".idle").exists()


@pytest.mark.parametrize("words", [WORDS, RELOAD], ids=["other-words", "the-commands-own-words"])
def test_a_waiting_reload_is_typed_at_a_bare_prompt_and_not_at_a_suggestion(rig, words):
    (rig.data / ".reload-pending").touch()
    rig.draw(frame(suggestion(words)))
    rig.tick()
    assert rig.verdict() == "IDLE" and rig.sent() == b""
    assert (rig.data / ".reload-pending").exists()
    rig.draw(EMPTY)
    rig.tick()
    assert rig.verdict() == "IDLE" and rig.sent() == b"/reload-plugins\r/reload-skills\r"
    assert not (rig.data / ".reload-pending").exists()


def test_a_recovery_prompt_is_typed_at_a_bare_prompt_and_not_at_a_suggestion(rig):
    """A turn has ended since the restart, so the box is at rest; the prompt is owed all the same."""
    rig.stamp(".interrupted", 60)
    rig.stamp(".turn-ended", 30)
    rig.draw(frame(suggestion(WORDS)))
    rig.tick()
    assert rig.verdict() == "IDLE" and rig.sent() == b""
    assert (rig.data / ".interrupted").exists() and rig.rows("work_resume_failed") == []
    rig.draw(EMPTY)
    rig.tick()
    assert rig.sent() == PROMPT.encode() + b"\r"
    assert [row["data"] for row in rig.rows("work_resume_prompt")] == [{"outcome": "submitted"}]


def test_a_command_that_landed_late_is_never_idle_and_never_typed_again(rig):
    (rig.data / ".reload-pending").touch()
    rig.draw(frame(RELOAD))
    rig.tick()
    assert rig.verdict() == "HELD"
    assert rig.sent() == b"" and (rig.data / ".reload-pending").exists()


def test_a_suggestion_takes_no_compact(tmp_path):
    """/compact is still typed at a bare prompt alone."""
    rig = CompactRig(tmp_path)
    screen = (Path(__file__).parent / "fixtures/pane-states/compact-idle-before-turn.txt").read_text(encoding="utf-8")
    assert BARE in screen
    rig.show("", text=screen.replace(BARE, f'❯{NBSP}Try "{WORDS}"\n'))
    rig.request()
    rig.tick()
    assert rig.keys() == [] and rig.pending()
