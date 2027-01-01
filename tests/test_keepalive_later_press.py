"""keepalive's later press (#3041): one Enter, once per message, for a delivery left in its box.

A send whose Enter did not take leaves its text in the recipient's input box, and
the send's own repair looks only twice, within about 22 s of the send. keepalive
looks every tick: a box holding one tracked delivery, seen the same at two looks
at least 60 s apart, gets one Enter (keepalive.sh, held_press_tick).

Every test drives the REAL keepalive.sh tick, through the compact test's rig (the
real lib-common.sh and compaction-slot.py, plane rows caught by a stand-in for
emit_fleet_event), against a REAL tmux server on a private socket under its own
TMUX_TMPDIR. Its one pane runs tests/fixtures/redraw-box-stub.py, which draws the
frame a test writes and logs every byte the pane is sent, so a test counts the
Enters that reached the program in the pane. The stub keeps the box as drawn after
an Enter, as a box whose Enter did not take does. The 60 s are read from
data/.held-press, which a test ages instead of waiting.

On a keepalive without the later press, every test that takes a first look fails
at it: none is recorded and no key is sent. The boxes that are not one tracked
delivery get no look and no key there too.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from claudlobby.plane.emit_api import emit_batch
from tests.plane_fixtures import plane_root
from tests.plane_setup import initialize_plane
from tests.test_keepalive_compact import LIB, RECORDER, Rig as CompactRig

STUB = Path(__file__).resolve().parent / "fixtures" / "redraw-box-stub.py"
# The compact rig's bot.conf names this socket (BOT_SERVICE); the session is the bot dir's name.
SOCKET, SESSION = "com.k.b1", "b1"
COLS, ROWS = 100, 24

MSG = "msg_" + "30410000" * 4
OTHER = "msg_" + "e" * 32
NBSP = chr(0xA0)
RULE = "─" * 80
STATUS = "  ⏵⏵ auto mode on (shift+tab to cycle)"
HEAD = f"[Claudlobby ordinary message] Message: {MSG} From: bot:kfleet/mgr"
TRAILER = f"⟦plane:{MSG}⟧"


def frame(*box: str, above: tuple[str, ...] = ("● Done. The earlier turn's last line.",)) -> str:
    """A Claude Code screen in the captured layout: output, the rule, the box (its first
    line behind the glyph and its NBSP, the rest indented), the rule and the status line,
    drawn at the foot of the pane."""
    first, *rest = box or ("",)
    lines = [*above, "", RULE, f"❯{NBSP}{first}", *(f"  {line}" for line in rest), RULE, STATUS]
    return "\n" * (ROWS - 1 - len(lines)) + "\n".join(lines) + "\n"


HELD = frame(HEAD, "To: bot:kfleet/b1 Kind: chat. A delivery whose Enter did not take.", TRAILER)
CHANGED = frame(HEAD, "To: bot:kfleet/b1 Kind: chat. A delivery whose Enter did not take, redrawn.", TRAILER)
BUSY = frame(HEAD, "To: bot:kfleet/b1 Kind: chat. Typed while a turn runs.", TRAILER,
             above=("✻ Cogitating… (12s · esc to interrupt)",))
EMPTY = frame()

# A box taller than the pane: its top border reads "↑ N more" in place of its first
# rows, the prompt line among them; the rows in view are the message's tail, indented,
# then the rule, a blank row and the footer (the shape of the captured tall boxes).
MARK = "─── ↑ 22 more " + "─" * 60 + " NAME-20261126-1600 ─"


def marked(*rows: str, above: tuple[str, ...] = ("● Done. The earlier turn's last line.", ""),
           border: str = MARK) -> str:
    lines = [*above, border, *(f"  {row}" for row in rows), RULE, "", "  ⏵⏵ auto mode on · 3 shells"]
    return "\n" * (ROWS - 1 - len(lines)) + "\n".join(lines) + "\n"


TAIL = marked("xxxx xxxx xx xxx. xxxxx xx xxxx", f"the rest of the message {TRAILER}")

# The compact rig's plane recorder, and stand-ins for the press record's write and its
# read-back. The write notes how many bytes the pane had been sent when it ran, records
# the row and answers RIG_COMMIT_RC (0, committed, by default); the read-back answers
# RIG_READ_RC when set, else reads the recorded rows. RIG_PLANE=real keeps the real
# doors, with the plane switched off as the rig runs it (PLANE_EMIT_DISABLED=1).
PLANE = RECORDER.replace('. "{real}"\n', '. "{real}"\n[ "${{RIG_PLANE:-}}" = real ] && return 0\n', 1) + r'''
fleet_event_commit() {{
    wc -c < "$RIG_KEY_LOG" | tr -d ' ' >> "$RIG_RECORDED_AT"
    emit_fleet_event "$@"
    return "${{RIG_COMMIT_RC:-0}}"
}}
fleet_event_recorded() {{
    [ -z "${{RIG_READ_RC:-}}" ] || return "$RIG_READ_RC"
    grep -F "$1" "$COMPACT_TEST_EVENTS" | grep -qF "$2"
}}
'''


class Rig(CompactRig):
    """The compact test's bot, its lib and plane recorder, and a real tmux server in place
    of its stub."""

    def __init__(self, tmp_path: Path, tmux: str, sockets: Path):
        super().__init__(tmp_path)
        self.tmux = tmux
        self.frame_file = tmp_path / "frame.txt"
        self.key_log = tmp_path / "keys.log"
        self.recorded_at = tmp_path / "recorded-at.txt"
        self.attached = False
        (self.lib / "lib-common.sh").write_text(PLANE.format(real=LIB / "lib-common.sh"))
        self.env.update({"TMUX_BIN": tmux, "TMUX_TMPDIR": str(sockets),
                         "RIG_KEY_LOG": str(self.key_log), "RIG_RECORDED_AT": str(self.recorded_at)})

    def start(self) -> None:
        self.frame_file.write_text(EMPTY, encoding="utf-8")
        self.key_log.write_bytes(b"")
        self.t("-f", "/dev/null", "new-session", "-d", "-x", str(COLS), "-y", str(ROWS), "-s", SESSION,
               shlex.join([sys.executable, str(STUB), str(self.frame_file), str(self.key_log)]))
        # A client attached later must not resize the pane under its frame.
        self.t("set-option", "-g", "window-size", "manual")
        self._drawn(EMPTY)

    def stop(self) -> None:
        if self.attached:
            self.detach()
        self.t("kill-server", check=False)

    def t(self, *args: str, check: bool = True, socket: str = SOCKET) -> subprocess.CompletedProcess:
        return subprocess.run([self.tmux, "-L", socket, *args], env=self.env, capture_output=True, text=True,
                              timeout=10, check=check)

    def _until(self, done, what: str) -> None:
        deadline = time.monotonic() + 10
        while not done():
            if time.monotonic() > deadline:
                raise AssertionError(f"never {what}:\n{self.capture()}")
            time.sleep(0.05)

    def capture(self) -> str:
        return self.t("capture-pane", "-p", "-t", SESSION).stdout

    def _drawn(self, text: str) -> None:
        want = [line.rstrip() for line in text.splitlines()]
        self._until(lambda: [line.rstrip() for line in self.capture().splitlines()][:len(want)] == want,
                    "drew the frame")

    def draw(self, text: str) -> None:
        """Replace the frame (a new file, which the stub redraws) and wait until the pane shows it."""
        new = self.frame_file.with_suffix(".new")
        new.write_text(text, encoding="utf-8")
        os.replace(new, self.frame_file)
        self._drawn(text)

    def attach(self) -> None:
        """A client attached to the bot's session, from the pane of a second private server."""
        self.t("-f", "/dev/null", "new-session", "-d", "-x", str(COLS), "-y", str(ROWS + 1), "-s", "outer",
               shlex.join(["env", "-u", "TMUX", self.tmux, "-L", SOCKET, "attach", "-t", SESSION]),
               socket="outer")
        self.attached = True
        self._until(lambda: self.shown("#{session_attached}") == "1", "attached")

    def detach(self) -> None:
        self.t("kill-server", check=False, socket="outer")
        self.attached = False
        self._until(lambda: self.shown("#{session_attached}") == "0", "detached")

    def shown(self, fmt: str) -> str:
        return self.t("display-message", "-p", "-t", SESSION, fmt).stdout.strip()

    # --- the later press's records ----------------------------------------------------
    def sent(self) -> bytes:
        return self.key_log.read_bytes()

    def candidate(self) -> list[str] | None:
        path = self.data / ".held-press"
        return path.read_text().rstrip("\n").split("\t") if path.exists() else None

    def age(self, seconds: int) -> None:
        """The fake clock: the first look moved <seconds> into the past."""
        msg, sha, _ = self.candidate()
        (self.data / ".held-press").write_text(f"{msg}\t{sha}\t{int(time.time()) - seconds}\n")

    def pressed(self) -> list[str]:
        path = self.data / ".held-pressed"
        return path.read_text().split() if path.exists() else []

    def press_log(self) -> list[str]:
        path = self.bot / "keepalive.log"
        return [line for line in (path.read_text().splitlines() if path.exists() else []) if " HELD-PRESS " in line]

    def look_twice(self, box: str = HELD) -> None:
        """The first look at <box>, then the clock moved past the 60 s."""
        self.draw(box)
        self.tick()
        assert self.sent() == b"" and self.candidate()[0] == MSG
        self.age(61)


@pytest.fixture
def rig(tmp_path):
    tmux = shutil.which("tmux")
    assert tmux, "the later press is tested on a real tmux"
    with TemporaryDirectory(prefix="klp-", dir="/tmp") as sockets:
        r = Rig(tmp_path, tmux, Path(sockets))
        try:
            r.start()
            yield r
        finally:
            r.stop()


def _logged(rig: Rig, text: str) -> bool:
    return any(text in line for line in rig.press_log())


# --- the press ----------------------------------------------------------------------

def test_a_delivery_held_the_same_at_two_looks_60_s_apart_gets_one_enter(rig):
    rig.look_twice()
    rig.tick()
    assert rig.sent() == b"\r"
    assert rig.pressed() == [MSG] and rig.candidate() is None
    [row] = rig.rows("delivery_enter_repaired")
    data = row["data"]
    assert (data["msg_id"], data["phase"], data["match"], data["enters"]) == (MSG, "later", "text", 1)
    assert 61 <= data["waited_s"] < 120 and data["first_seen"].endswith("Z")
    assert _logged(rig, f"pressed one Enter for {MSG}")


def test_never_a_second_enter_for_the_same_message(rig):
    rig.look_twice()
    rig.tick()
    rig.tick()
    rig.tick()
    assert rig.sent() == b"\r" and rig.candidate() is None
    assert len(rig.rows("delivery_enter_repaired")) == 1


def test_a_look_under_60_s_after_the_first_presses_nothing(rig):
    rig.look_twice()
    rig.age(55)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate()[0] == MSG
    rig.age(60)
    rig.tick()
    assert rig.sent() == b"\r"


# --- the press record ---------------------------------------------------------------

def test_the_press_record_is_committed_and_read_back_before_the_enter(rig):
    rig.look_twice()
    rig.tick()
    assert rig.recorded_at.read_text().split() == ["0"] and rig.sent() == b"\r"


@pytest.mark.parametrize("env, why", [
    ({"RIG_COMMIT_RC": "6"}, "press_record_uncommitted:6"),
    ({"RIG_COMMIT_RC": "3"}, "press_record_uncommitted:3"),
    ({"RIG_READ_RC": "1"}, "press_record_unread:1"),
    ({"RIG_READ_RC": "3"}, "press_record_unread:3"),
    ({"RIG_PLANE": "real"}, "press_record_uncommitted:1"),
], ids=["staged-only", "emission-failed", "not-read-back", "plane-unreadable", "plane-disabled"])
def test_a_press_record_not_committed_and_read_back_means_no_enter_for_that_message(rig, env, why):
    rig.look_twice()
    rig.env.update(env)
    rig.tick()
    assert rig.sent() == b"" and _logged(rig, f"no Enter for {MSG}: {why}")
    rig.env.update({"RIG_COMMIT_RC": "0", "RIG_READ_RC": "", "RIG_PLANE": ""})
    rig.age(61)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None and rig.pressed() == [MSG]


def test_the_read_back_finds_the_press_record_on_a_real_plane(tmp_path):
    root = plane_root(tmp_path)
    initialize_plane(root)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5))
    row = {"msg_id": MSG, "phase": "later", "match": "text", "enters": 1, "first_seen": at, "waited_s": 61}
    # The row as emit_fleet_event lands it.
    emit_batch(root, [{"event_type": "system", "emitter": "keepalive", "fleet": "kfleet",
                       "source_ref": "fleet-events:sha:" + "3041" * 8, "occurred_at": at,
                       "payload": {"event": "delivery_enter_repaired", "subject_kind": "actor",
                                   "subject": "bot:kfleet/b1",
                                   "data": {"source": "keepalive", "legacy_ts": at, "data": row}}}])

    def recorded(msg: str, at_root: Path = root) -> int:
        # keepalive's own bound: two minutes before the write.
        script = ('. "$1"; since=$(epoch_to_iso_utc "$(( $(date +%s) - 120 ))"); '
                  'fleet_event_recorded delivery_enter_repaired "$2" "$since" b1')
        env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(tmp_path),
               "CLAUDLOBBY_ROOT": str(at_root), "FLEET_NAME": "kfleet"}
        return subprocess.run(["bash", "-c", script, "_", str(LIB / "lib-common.sh"),
                               f'"msg_id":"{msg}","phase":"later"'],
                              env=env, capture_output=True, timeout=60).returncode

    assert (recorded(MSG), recorded(OTHER), recorded(MSG, tmp_path / "no-plane")) == (0, 1, 3)


# --- what stops it ------------------------------------------------------------------

def test_a_box_emptied_between_the_looks_drops_the_first_look(rig):
    rig.look_twice()
    rig.draw(EMPTY)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None and not (rig.data / ".held").exists()
    rig.draw(HELD)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate()[0] == MSG


def test_a_box_that_changed_between_the_looks_starts_the_60_s_again(rig):
    rig.look_twice()
    first = rig.candidate()
    rig.draw(CHANGED)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate()[0] == MSG and rig.candidate()[1] != first[1]
    rig.age(61)
    rig.tick()
    assert rig.sent() == b"\r"


@pytest.mark.parametrize("how", ["tool-call-marker", "running-turn-frame", "configured-busy"])
def test_a_running_turn_drops_the_first_look_and_gets_no_enter(rig, how):
    rig.look_twice()
    if how == "tool-call-marker":
        rig.markers(tool=int(time.time()))
    elif how == "configured-busy":
        # Above the tick's last ten lines, with the same tracked text in the box.
        rig.conf["KEEPALIVE_BUSY_PATTERNS"] = "'^Building [[:digit:]]+$'"
        rig.draw("Building 42" + HELD)
    else:
        rig.draw(BUSY)
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None and not rig.pressed()
    assert not rig.rows("delivery_enter_repaired")


def test_a_compaction_lease_naming_the_bot_gets_no_enter_and_keeps_the_first_look(rig):
    rig.look_twice()
    r = subprocess.run(["python3", "-S", "-E", str(LIB / "compaction-slot.py"), "take",
                        "--fleet", "kfleet", "--bot", "b1", "--json"],
                       capture_output=True, text=True, env=rig.env, timeout=30)
    assert r.returncode == 0, r.stderr
    rig.tick()
    assert rig.sent() == b"" and rig.candidate()[0] == MSG
    assert _logged(rig, f"no Enter for {MSG}: compacting")


@pytest.mark.parametrize("box", [
    frame("[Pasted text #3 +1 lines]"),
    frame("let me check the logs first"),
    frame(f"[Claudlobby ordinary message] Message: {OTHER} From: bot:kfleet/mgr", f"⟦plane:{OTHER}⟧",
          HEAD, TRAILER),
    frame("notes I was typing", HEAD, TRAILER),
], ids=["paste-chip", "typed-text-no-trailer", "two-trailers", "text-before-the-envelope"])
def test_a_box_that_is_not_one_tracked_delivery_gets_no_look(rig, box):
    rig.draw(box)
    rig.tick()
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None and (rig.data / ".held").exists()


def test_a_client_attached_gets_no_enter_until_it_leaves(rig):
    rig.look_twice()
    rig.attach()
    rig.tick()
    assert rig.sent() == b"" and rig.candidate()[0] == MSG
    assert _logged(rig, f"no Enter for {MSG}: client_attached")
    rig.detach()
    rig.tick()
    assert rig.sent() == b"\r"
    assert rig.rows("script_error") == []  # a "no" that it expects is no error, in a Mac's bash 3.2 either (#1707)


def test_copy_mode_with_no_client_is_left_and_the_enter_lands(rig):
    rig.look_twice()
    rig.t("copy-mode", "-t", SESSION)
    assert rig.shown("#{pane_in_mode}") == "1"
    rig.tick()
    assert rig.shown("#{pane_in_mode}") == "0" and rig.sent() == b"\r"


def test_copy_mode_with_a_client_attached_is_left_alone_and_gets_no_enter(rig):
    rig.look_twice()
    rig.attach()
    rig.t("copy-mode", "-t", SESSION)
    rig.tick()
    assert rig.sent() == b"" and rig.shown("#{pane_in_mode}") == "1"


# --- a box taller than the pane: tail -----------------------------------------------
# Its first rows are out of view, so the rows in view cannot show that the box holds
# only this message. keepalive presses it only when the box was read empty at most
# 150 s before it became held (data/.held-after-empty), with no client attached at
# either look.

def test_a_tall_box_read_empty_just_before_it_held_gets_one_enter_matched_as_tail(rig):
    rig.tick()
    assert (rig.data / ".box-empty").exists()
    rig.look_twice(TAIL)
    assert (rig.data / ".held-after-empty").exists() and not (rig.data / ".box-empty").exists()
    rig.tick()
    assert rig.sent() == b"\r" and rig.pressed() == [MSG]
    [row] = rig.rows("delivery_enter_repaired")
    assert (row["data"]["msg_id"], row["data"]["match"], row["data"]["enters"]) == (MSG, "tail", 1)


@pytest.mark.parametrize("stamp_age", [None, 151], ids=["never-read-empty", "read-empty-151-s-before"])
def test_a_tall_box_not_read_empty_just_before_it_held_gets_no_enter(rig, stamp_age):
    if stamp_age is not None:
        rig.tick()
        (rig.data / ".box-empty").write_text(f"{int(time.time()) - stamp_age}\n")
    rig.draw(TAIL)
    rig.tick()
    assert rig.candidate() is None and not (rig.data / ".held-after-empty").exists()
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None


def test_a_tall_box_whose_last_rows_are_out_of_view_too_gets_no_look(rig):
    rig.tick()
    rig.draw(marked(f"xx {TRAILER}", border="─── ↑ 5 more · ↓ 3 more " + "─" * 50 + " NAME-20261126-1600 ─"))
    rig.tick()
    assert rig.candidate() is None
    rig.tick()
    assert rig.sent() == b""


def test_a_tall_box_with_a_client_attached_at_the_first_look_gets_no_enter(rig):
    rig.tick()
    rig.draw(TAIL)
    rig.attach()
    rig.tick()
    assert (rig.data / ".held-after-empty").exists() and rig.candidate() is None
    rig.tick()
    assert rig.sent() == b"" and rig.candidate() is None


def test_a_second_send_into_a_tall_box_under_an_empty_prompt_line_is_refused(rig):
    """The real send on the frame: a box under a "↑ N more" border reads held even with
    an empty prompt line in the transcript above it, so nothing is typed behind it."""
    rig.draw(marked("xxxx", f"end {TRAILER}", above=(f"❯{NBSP}", "")))
    r = subprocess.run(["bash", "-c", '. "$1"; set +e; pane_send_verified "$2" "$3" "$4"', "send",
                        str(rig.lib / "lib-common.sh"), SOCKET, SESSION, "a second message"],
                       env=rig.env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 4 and rig.sent() == b"", r.stderr
