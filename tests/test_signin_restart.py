"""A signed-out bot comes back after a new Claude sign-in, and never while it is at work.

The keepalive cases drive the REAL keepalive.sh tick through the compaction test's rig. The frame
``signed-out-idle`` is Claude Code 2.1.354's own screen after it refused a made-up token."""
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_keepalive_compact import Rig

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"
FRAME = (Path(__file__).parent / "fixtures/pane-states/signed-out-idle.txt").read_text(encoding="utf-8")
FOOTER = "bypass permissions on (shift+tab to cycle)"
HINT = 'Try "Once fixed, send a message"'

# The service manager: a restart is written down and starts a session, doing what start-bot.sh does with the
# turn flag. With "slow", as on a Mac, it returns first and the old session is still there.
SERVICE = r'''
svc_is_registered() { [ ! -e "$STUB_DIR/deenrolled" ]; }
svc_kick() {
    SVC_KICK_SELECTED=1
    [ ! -e "$STUB_DIR/kick-fails" ] || return 7
    "$2" "test unit"
    echo "$CLAUDLOBBY_START_CAUSE" >> "$STUB_DIR/kicks"
    [ ! -e "$STUB_DIR/slow" ] || return 0
    [ ! -e "$1/data/.turn-open" ] || mv "$1/data/.turn-open" "$1/data/.interrupted"
    touch "$1/data/.spawn"
}
'''


class SignedOut(Rig):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        with open(self.lib / "lib-common.sh", "a") as stream:
            stream.write(SERVICE)
        self.show("idle-before-turn", text=FRAME)
        (self.data / ".signed-out").write_text(f"{self.now - 500}\n")
        self.at(self.data / ".spawn", 3600)
        self.settings = tmp_path / ".env"
        self.saved(ago=60)

    def at(self, path, ago):
        path.touch()
        os.utime(path, (self.now - ago, self.now - ago))

    def saved(self, *, ago, path=None):
        """A sign-in saved ``ago`` seconds ago; the value is never read."""
        path = path or self.settings
        path.write_text("export A=1\n")
        self.at(path, ago)

    def kicks(self):
        path = self.stub_dir / "kicks"
        return path.read_text().splitlines() if path.exists() else []

    def log(self):
        return (self.bot / "keepalive.log").read_text()


@pytest.fixture
def rig(tmp_path):
    return SignedOut(tmp_path)


def test_a_new_sign_in_restarts_the_bot_once_and_owes_it_the_refused_message(rig):
    rig.tick()
    assert rig.kicks() == ["watchdog"] and "new Claude sign-in" in rig.log()
    assert (rig.data / ".interrupted").exists() and rig.keys() == []
    assert (rig.data / ".signed-out").exists(), "only a turn that succeeds proves the new sign-in"
    rig.tick()  # the session is newer than the settings now
    assert rig.kicks() == ["watchdog"]


def test_a_restart_that_is_slow_to_start_is_not_done_twice(rig):
    (rig.stub_dir / "slow").touch()
    rig.tick()
    rig.tick()
    assert rig.kicks() == ["watchdog"] and rig.keys() == []
    assert (rig.data / ".turn-open").exists() and not (rig.data / ".interrupted").exists(), "the new session's prompt"


def test_a_file_dated_in_the_future_gets_one_restart(rig):
    rig.saved(ago=-86400)
    rig.tick()
    rig.tick()
    assert rig.kicks() == ["watchdog"]
    rig.saved(ago=-90000)  # saved once more
    (rig.data / ".interrupted").unlink()
    rig.tick()
    assert rig.kicks() == ["watchdog"] * 2


def test_words_typed_after_the_ticks_first_look_are_kept(rig):
    typed = FRAME.replace(HINT, "half a message")
    with open(rig.lib / "lib-common.sh", "a") as stream:  # they arrive while the tick waits for the send lock
        stream.write('eval "$(declare -f _pane_with_send_lock | sed 1s/_pane_with_send_lock/_real_send_lock/)"\n'
                     '_pane_with_send_lock() { TYPED=1; _real_send_lock "$@"; }\n'
                     'eval "$(declare -f pane_capture | sed 1s/pane_capture/_real_capture/)"\n'
                     'pane_capture() { if [ -n "${TYPED:-}" ]; then cat "$STUB_DIR/typed"; else _real_capture "$@"; fi; }\n')
    (rig.stub_dir / "typed").write_text(typed, encoding="utf-8")
    rig.tick()
    assert rig.kicks() == [] and "the restart waits" in rig.log()


def test_a_sign_in_saved_before_the_refusal_still_counts(rig):
    """The bot was idle when the person signed in; its next message met the old sign-in."""
    rig.saved(ago=1000)
    rig.tick()
    assert rig.kicks() == ["watchdog"]


def test_the_bots_own_settings_file_counts_too(rig):
    rig.saved(ago=7200)
    rig.saved(ago=60, path=rig.bot / ".env")
    rig.tick()
    assert rig.kicks() == ["watchdog"]


@pytest.mark.parametrize("case", ["no new sign-in", "not signed out", "a turn open", "working", "a shell in the background",
                                  "text in the box", "a menu", "a tool call just now"])
def test_a_bot_is_left_alone(rig, case):
    if case == "no new sign-in":
        rig.saved(ago=7200)
    elif case == "not signed out":
        (rig.data / ".signed-out").unlink()
    elif case == "a turn open":
        (rig.data / ".turn-open").touch()
    elif case == "working":
        rig.show("running-turn")
    elif case == "a shell in the background":
        assert FOOTER in FRAME
        rig.show("idle-before-turn", text=FRAME.replace(FOOTER, "bypass permissions on · 1 shell · ↓ to manage"))
    elif case == "text in the box":
        rig.show("idle-before-turn", text=FRAME.replace(HINT, "half a message"))
    elif case == "a menu":
        rig.show("question-menu")
    elif case == "a tool call just now":
        rig.markers(tool=rig.now)
    rig.tick()
    assert rig.kicks() == [] and not (rig.data / ".interrupted").exists()


def test_a_bot_stopped_meanwhile_is_not_started_and_owes_nothing(rig):
    (rig.stub_dir / "deenrolled").touch()
    rig.tick()
    assert rig.kicks() == [] and not (rig.data / ".interrupted").exists() and not (rig.data / ".turn-open").exists()


def test_a_restart_that_fails_is_said_and_owes_nothing(rig):
    (rig.stub_dir / "kick-fails").touch()
    rig.tick()
    assert "failed (rc 7)" in rig.log() and not (rig.data / ".interrupted").exists()
    assert not (rig.data / ".turn-open").exists()


# supervisor.sh's idle answer, which bot restart and updates wait for.
def _idle(tmp_path, frame, marks):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "lib-common.sh").write_text(f'''. "{LIB}/lib-common.sh"
tmux_socket_for_bot() {{ printf s; }}
bot_conf_get_path() {{ printf /t; }}
tmux_session_name() {{ printf b; }}
pane_capture() {{ cat "$FRAME"; }}
bot_tmux() {{ case "$2" in list-panes) echo 42 ;; *) echo 1700000000 ;; esac; }}
''')
    bot = tmp_path / "bot"
    (bot / "data").mkdir(parents=True)
    for mark in marks.split():
        (bot / "data" / mark).touch()
    (tmp_path / "frame").write_text(frame, encoding="utf-8")
    result = subprocess.run(
        ["bash", "-c", f'. "{LIB}/supervisor.sh"; _SUPERVISOR_LIB_DIR="{lib}"; svc_bot_native_session "{bot}" s /t'],
        capture_output=True, text=True, timeout=60,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "en_US.UTF-8", "FRAME": str(tmp_path / "frame")})
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().split("\t")[2]


ENDED = ".signed-out .turn-ended"


@pytest.mark.parametrize("frame, marks, answer", [
    (FRAME, ENDED, "idle"), (FRAME, ENDED + " .turn-open", "unready"),
    (FRAME, ".signed-out", "unready"),  # no word from the turn hooks
    (FRAME, ".turn-ended", "unready"),  # not refused: only a bare prompt is idle, as before
    (FRAME.replace(FOOTER, "bypass permissions on · 1 shell · ↓ to manage"), ENDED, "unready"),
    (FRAME.replace(HINT, "half a message"), ENDED, "unready"),
    (FRAME.replace("∷ Please", "✻ Baking… (3s)\n\n∷ Please"), ENDED, "unready"),
    (FRAME.replace("❯ " + HINT, ""), ENDED, "unready"),
])
def test_a_refused_bots_box_with_a_hint_is_idle_only_when_nothing_runs(tmp_path, frame, marks, answer):
    assert _idle(tmp_path, frame, marks) == answer
