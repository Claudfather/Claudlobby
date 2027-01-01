"""A signed-out bot comes back after a new Claude sign-in, and never while it is at work.

The keepalive cases drive the REAL keepalive.sh tick through the compaction test's rig. The frame
``signed-out-idle`` is Claude Code 2.1.354's own screen after it refused a made-up token."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from claudlobby import stop_record
from tests.test_keepalive_compact import Rig
from tests.test_work_resume import REFUSED_PROMPT, _refuse, _start, _start_block

LIB = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"
FRAME = (Path(__file__).parent / "fixtures/pane-states/signed-out-idle.txt").read_text(encoding="utf-8")
FOOTER = "bypass permissions on (shift+tab to cycle)"
HINT = 'Try "Once fixed, send a message"'
RESUMED = FRAME.replace(HINT, "")  # the bare prompt a real session showed after --resume

# The service manager: a restart is written down and starts a session, through start-bot.sh's own block. With
# "slow", as on a Mac, it returns first and the old session is still there.
SERVICE = r'''
_fake_start() { local _native_mode=resume; eval "$(cat "$STUB_DIR/start-block")"; }
svc_kick() {
    SVC_KICK_SELECTED=1
    [ ! -e "$STUB_DIR/kick-fails" ] || return 7
    "$2" "test unit"
    echo "$CLAUDLOBBY_START_CAUSE" >> "$STUB_DIR/kicks"
    [ ! -e "$STUB_DIR/slow" ] || return 0
    _fake_start
    touch "$1/data/.spawn"
}
'''


class SignedOut(Rig):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env["PANE_SEND_CHUNK_BYTES"] = "4000"  # the whole prompt in one keystroke the stub can log
        with open(self.lib / "lib-common.sh", "a") as stream:
            stream.write(SERVICE)
        (self.stub_dir / "start-block").write_text(_start_block())
        self.show("idle-before-turn", text=FRAME)
        (self.data / ".signed-out").write_text(f"{self.now - 500}\n")
        self.at(self.data / ".spawn", 3600)
        self.settings = tmp_path / ".env"
        self.units = [tmp_path / ".config/systemd/user/com.k.b1.service", tmp_path / "Library/LaunchAgents/com.k.b1.plist"]
        for unit in self.units:
            unit.parent.mkdir(parents=True)
            unit.touch()
        self.saved(ago=60)

    def at(self, path, ago):
        path.touch()
        os.utime(path, (self.now - ago, self.now - ago))

    def restarted(self, mode="resume"):
        """Somebody else restarted it: a planned restart, an update, a person."""
        _start(self.bot, mode)
        (self.data / ".spawn").touch()
        self.show("idle-before-turn", text=RESUMED)

    def prompts(self):
        return self.keys().count("TEXT " + REFUSED_PROMPT)

    def stopped(self):
        """`bot stop`: its record first, then the service file goes."""
        stop_record.write_stop(self.bot, by="operator", reason="parked", request_id="r-1")
        for unit in self.units:
            unit.unlink()

    def session_gone(self):
        (self.tmp / "tmux").write_text("#!/bin/bash\nexit 1\n")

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
    assert rig.kicks() == ["watchdog"] and "new Claude sign-in" in rig.log() and rig.keys() == []
    assert (rig.data / ".signed-out").exists(), "only a turn that succeeds proves the new sign-in"
    rig.show("idle-before-turn", text=RESUMED)  # the resumed session: a bare prompt
    rig.tick()
    rig.tick()
    assert rig.prompts() == 1 and rig.kicks() == ["watchdog"]


def test_a_restart_that_is_slow_to_start_is_not_done_twice(rig):
    (rig.stub_dir / "slow").touch()
    rig.tick()
    rig.tick()
    assert rig.kicks() == ["watchdog"] and rig.keys() == [], "nothing is typed into the old session"
    rig.restarted()  # the session comes up at last
    rig.tick()
    assert rig.kicks() == ["watchdog"] and rig.prompts() == 1


def test_a_file_dated_in_the_future_gets_one_restart(rig):
    rig.saved(ago=-86400)
    rig.tick()
    rig.tick()
    assert rig.kicks() == ["watchdog"]
    rig.saved(ago=60, path=rig.bot / ".env")
    rig.at(rig.data / ".spawn", 3600)
    rig.tick()  # another file, saved for the first time
    assert rig.kicks() == ["watchdog"] * 2
    (rig.bot / ".env").unlink()  # fewer files than were tried is nothing new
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


@pytest.mark.parametrize("case", ["no new sign-in", "not signed out", "a turn open", "working", "configured busy", "a shell in the background",
                                  "text in the box", "a draft that starts with an empty line", "a menu", "a tool call just now", "a tool call since"])
def test_a_bot_is_left_alone(rig, case):
    if case == "no new sign-in":
        rig.saved(ago=7200)
    elif case == "not signed out":
        (rig.data / ".signed-out").unlink()
    elif case == "a turn open":
        (rig.data / ".turn-open").touch()
    elif case == "working":
        rig.show("running-turn")
    elif case == "configured busy":
        rig.conf["KEEPALIVE_BUSY_PATTERNS"] = "'^Building [[:digit:]]+$'"
        rig.show("idle-before-turn", text="Building 42\n" + FRAME)
    elif case == "a shell in the background":
        assert FOOTER in FRAME
        rig.show("idle-before-turn", text=FRAME.replace(FOOTER, "bypass permissions on · 1 shell · ↓ to manage"))
    elif case == "text in the box":
        rig.show("idle-before-turn", text=FRAME.replace(HINT, "half a message"))
    elif case == "a draft that starts with an empty line":
        rig.show("idle-before-turn", text=FRAME.replace(HINT, "\n  half a message"))
    elif case == "a menu":
        rig.show("question-menu")
    elif case == "a tool call just now":
        rig.markers(tool=rig.now)
    elif case == "a tool call since":  # it signed in by itself; the turn was cut off before the hook could clear the record
        rig.at(rig.data / ".signed-out", 1500)
        rig.at(rig.data / ".last-tool-call", 1000)
    rig.tick()
    assert rig.kicks() == [] and not (rig.data / ".interrupted").exists()


def test_a_bot_with_no_service_is_not_started(rig):
    """Its stop is not on record, and its session is still closing."""
    for unit in rig.units:
        unit.unlink()
    rig.tick()
    assert rig.kicks() == [] and "explicit bot start required" in rig.log()


def test_a_stop_that_has_only_been_recorded_is_respected(rig):
    """`bot stop` writes its record before the service file goes."""
    stop_record.write_stop(rig.bot, by="operator", reason="parked", request_id="r-1")
    rig.tick()
    assert rig.kicks() == [] and not (rig.data / ".signin-restart").exists()


def test_the_restart_waits_for_a_compaction(rig):
    taken = subprocess.run(["python3", "-S", "-E", str(LIB / "compaction-slot.py"), "take", "--fleet", "kfleet", "--bot", "b1", "--json"],
                           capture_output=True, text=True, env=rig.env, timeout=30)
    assert taken.returncode == 0, taken.stderr
    rig.tick()
    assert rig.kicks() == [] and "the restart waits" in rig.log() and not (rig.data / ".signin-restart").exists()


@pytest.mark.parametrize("on_purpose", [True, False])
def test_a_bot_whose_session_is_gone_stays_stopped_only_when_stopped_on_purpose(rig, on_purpose):
    """Claude refused it, it was stopped or it crashed, and then a person signed in again."""
    if on_purpose:
        rig.stopped()
    rig.session_gone()
    for ago in (60, 0):  # and again after a second new sign-in
        rig.saved(ago=ago)
        rig.tick()
    if on_purpose:
        assert rig.kicks() == [] and "explicit bot start required" in rig.log()
        assert stop_record.read_stop(rig.bot)["reason"] == "parked"
    else:
        assert rig.kicks()


def test_a_restart_that_fails_is_said_and_tried_once_and_the_message_is_still_owed(rig):
    (rig.stub_dir / "kick-fails").touch()
    for _ in range(3):
        rig.tick()
    [alert] = rig.rows("signin_restart_failed")
    assert "b1" in json.dumps(alert) and rig.rows("script_error") == []
    assert alert["data"]["bots"] == ["b1"]
    assert rig.log().count("failed (rc 7)") == 1 and not (rig.data / ".interrupted").exists()
    rig.restarted()  # the person followed the alert
    rig.tick()
    assert rig.prompts() == 1


@pytest.mark.parametrize("mode, prompts", [("resume", 1), ("fresh", 0)])
def test_a_restart_by_somebody_else_owes_a_resumed_conversation_only(rig, mode, prompts):
    rig.saved(ago=7200)  # nothing for keepalive to do
    rig.tick()
    rig.restarted(mode)
    rig.tick()
    assert rig.prompts() == prompts and rig.kicks() == []


def test_two_starts_while_still_refused_get_one_prompt_each(rig):
    rig.saved(ago=7200)
    for start in (1, 2):
        rig.restarted()
        for _ in range(2):
            rig.tick()
        assert rig.prompts() == start
        _refuse(rig.bot)  # Claude refuses the prompt as well
        (rig.data / ".turn-ended").touch()
        rig.show("idle-before-turn", text=FRAME)
        for _ in range(2):
            rig.tick()
        assert rig.prompts() == start
    assert rig.kicks() == [] and "FLEET ALERT" not in rig.log()
    assert rig.rows("work_resume_failed") == rig.rows("signin_restart_failed") == rig.rows("script_error") == []


def test_a_session_whose_start_is_not_known_is_left_alone(rig):
    (rig.data / ".spawn").unlink()
    rig.tick()
    assert rig.kicks() == []


def test_a_message_sent_while_the_tick_waited_is_kept(rig):
    """The box is empty again and its turn has not shown yet; only the screen has changed."""
    with open(rig.lib / "lib-common.sh", "a") as stream:
        stream.write('eval "$(declare -f _pane_with_send_lock | sed 1s/_pane_with_send_lock/_real_send_lock/)"\n'
                     '_pane_with_send_lock() { SENT=1; _real_send_lock "$@"; }\n'
                     'eval "$(declare -f pane_capture | sed 1s/pane_capture/_real_capture/)"\n'
                     'pane_capture() { if [ -n "${SENT:-}" ]; then cat "$STUB_DIR/sent"; else _real_capture "$@"; fi; }\n')
    (rig.stub_dir / "sent").write_text(FRAME.replace("∷ Please", "∷ One more thing\n\n∷ Please"), encoding="utf-8")
    rig.tick()
    assert rig.kicks() == [] and "the restart waits" in rig.log()


def test_the_file_a_link_leads_to_counts(rig, tmp_path):
    real = tmp_path / "settings"
    rig.saved(ago=60, path=real)
    rig.settings.unlink()
    rig.settings.symlink_to(real)
    os.utime(rig.settings, (rig.now - 7200,) * 2, follow_symlinks=False)
    rig.tick()
    assert rig.kicks() == ["watchdog"]


# The same native observation bot restart and managed updates wait for.
def _idle(tmp_path, frame, marks):
    from claudlobby.native_session import observe
    from claudlobby.standalone.supervision_inventory import Adapter

    def run(argv, **kwargs):
        assert argv[1:3] == ["-L", "s"]
        assert argv[argv.index("-t") + 1] == ("=bot:" if argv[3] == "list-panes" else "%7")
        assert kwargs["env"]["TMUX_TMPDIR"] == "/t"
        return subprocess.CompletedProcess(argv, 0, {"list-panes": "0:42:1700000000:%7\n", "capture-pane": frame}[argv[3]])

    bot = tmp_path / "bot"
    (bot / "data").mkdir(parents=True)
    (bot / "bot.conf").write_text("BOT_SERVICE=s\nTMUX_TMPDIR=/t\n")
    for mark in marks.split():
        (bot / "data" / mark).touch()
    result = observe(Adapter(runner=run), bot, "s", "/t")
    return "idle" if result["idle"] else "unready"


ENDED = ".signed-out .turn-ended"


@pytest.mark.parametrize("frame, marks, answer", [
    (FRAME, ENDED, "idle"), (FRAME, ENDED + " .turn-open", "unready"),
    (FRAME, ".signed-out", "unready"),  # no word from the turn hooks
    (FRAME, ".turn-ended", "unready"),  # not refused: only a bare prompt is idle, as before
    (FRAME.replace(FOOTER, "bypass permissions on · 1 shell · ↓ to manage"), ENDED, "unready"),
    (FRAME.replace(FOOTER, "bypass permissions on · ctrl+t to hide 2 agents"), ENDED, "unready"),
    (FRAME.replace(FOOTER, FOOTER + " · ← 1 agent"), ENDED, "idle"),  # other sessions of the login
    (FRAME.replace(FOOTER, FOOTER + " · 1 shell · ← 1 agent"), ENDED, "unready"),
    (FRAME.replace(HINT, "half a message"), ENDED, "unready"),
    (FRAME.replace("∷ Please", "✻ Baking… (3s)\n\n∷ Please"), ENDED, "unready"),
    (FRAME.replace("❯\u00a0" + HINT, ""), ENDED, "unready"),
])
def test_a_refused_bots_box_with_a_hint_is_idle_only_when_nothing_runs(tmp_path, frame, marks, answer):
    assert _idle(tmp_path, frame, marks) == answer
