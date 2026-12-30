"""keepalive's LIMIT verdict and its one resume per limit (#996).

Every test drives the REAL keepalive.sh tick (real lib-common, real
usage-limit.py) against a stateful tmux stub that serves live Claude Code
frames (tests/fixtures/pane-states/usage-limit-*.txt, captured from 2.1.292,
and from 2.1.299 for press-to-continue), records every key it is sent, and
moves the frame the way Claude Code does: a typed prompt shows in the input
box, an Enter submits it, and an Enter on the usage-limit menu closes it. The reset time in each frame is rewritten relative
to now, so "before the reset" and "after the reset" are the real clock's.

The failures each test names are the ones #996 ruled out: another menu gets no
keys, usage credits are never chosen (the wait option is chosen by its label,
never by position), the reset time decides when, and one action per limit.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from tests.fixtures.native_admission import admit_watchdog_fixture

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby/_runtime_scripts"
FIXTURES = REPO / "tests/fixtures/pane-states"
DOOR_FILES = (
    "keepalive.sh",
    "lib-common.sh",
    "supervisor.sh",
    "plane-emit.sh",
    "plane-socket-client.py",
    "usage-limit.py",
)
PROMPT_START = "Your usage limit has reset. Continue the task"

STUB = r'''#!/usr/bin/env python3
"""A tmux that serves one pane from STUB_DIR and records what it is sent."""
import os, sys
d = os.environ["STUB_DIR"]
args = sys.argv[1:]
if args[:1] == ["-L"]:
    args = args[2:]
def rd(n, default=""):
    try:
        return open(os.path.join(d, n), encoding="utf-8").read()
    except OSError:
        return default
def wr(n, s):
    open(os.path.join(d, n), "w", encoding="utf-8").write(s)
def log(s):
    open(os.path.join(d, "keys.log"), "a", encoding="utf-8").write(s + "\n")
cmd = args[0] if args else ""
if cmd == "has-session":
    sys.exit(0)
if cmd == "display-message":
    # The mode look before a send: a pane in no mode, no client attached.
    if args[-1:] == ["#{pane_in_mode} #{session_attached}"]:
        sys.stdout.write("0 0\n")
    sys.exit(0)
if cmd == "capture-pane":
    wr("capture-target", args[args.index("-t") + 1])
    if rd("refuse"):
        sys.exit(1)
    frame, typed = rd("frame"), rd("typed")
    if typed:
        lines = frame.split("\n")
        for i, l in enumerate(lines):
            if l.rstrip() in ("❯", "❯ ") or l == "❯ ":
                chunks = [typed[k:k + 76] for k in range(0, len(typed), 76)]
                lines[i:i + 1] = ["❯ " + chunks[0]] + ["  " + c for c in chunks[1:]]
                break
        frame = "\n".join(lines)
    sys.stdout.write(frame)
    sys.exit(0)
if cmd == "send-keys":
    rest = args[1:]
    if rest[:1] == ["-t"]:
        rest = rest[2:]
    if rest[:1] == ["-l"]:
        rest = rest[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        text = rest[0] if rest else ""
        log("TEXT " + text)
        wr("typed", rd("typed") + text)
        sys.exit(0)
    for key in rest:
        log("KEY " + key)
        if key == "Enter":
            if "What do you want to do?" in rd("frame"):
                wr("frame", rd("on_menu_enter", rd("frame")))
            elif rd("typed"):
                wr("frame", rd("on_submit", rd("frame")))
                wr("typed", "")
    sys.exit(0)
sys.exit(0)
'''


def _clock(epoch: int) -> str:
    """How Claude Code prints a reset minute within 24 hours, in UTC."""
    t = datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
    return t.strftime("%-I:%M%p").lower() + " (UTC)"


def _frame(name: str, reset_text: str) -> str:
    text = (FIXTURES / f"usage-limit-{name}.txt").read_text()
    for old in (
        "10:36am (America/New_York)",
        "10:45am (America/New_York)",
        "10:21am (America/New_York)",
        "10:45am",
    ):
        text = text.replace(
            old, reset_text if "(" in old else reset_text.split(" (")[0]
        )
    return text


class Rig:
    def __init__(self, tmp_path: Path, env_extra: dict, armed: bool):
        self.tmp = tmp_path
        self.lib = tmp_path / "lib"
        self.lib.mkdir()
        for name in DOOR_FILES:
            (self.lib / name).symlink_to(LIB / name)
        admit_watchdog_fixture(self.lib)
        self.stub_dir = tmp_path / "stub"
        self.stub_dir.mkdir()
        stub = tmp_path / "tmux"
        stub.write_text(STUB)
        stub.chmod(0o755)
        self.bot = tmp_path / "bots" / "b1"
        (self.bot / "data").mkdir(parents=True)
        conf = 'BOT_NAME="b1"\nFLEET_NAME="kfleet"\nBOT_SERVICE="com.k.b1"\nKEEPALIVE_LIMIT_RESUME_GRACE_S=0\n'
        if armed:
            conf += "KEEPALIVE_LIMIT_RESUME_ENABLED=1\n"
        (self.bot / "bot.conf").write_text(conf)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for name in ("systemctl", "launchctl"):
            native = bindir / name
            native.write_text("#!/bin/bash\nexit 0\n")
            native.chmod(0o755)
        (tmp_path / "state" / "pane-send").mkdir(parents=True)
        self.env = {
            "PATH": f"{bindir}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "TMUX_BIN": str(stub),
            "STUB_DIR": str(self.stub_dir),
            "CLAUDLOBBY_ROOT": str(tmp_path),
            "PLANE_EMIT_DISABLED": "1",
            "PANE_SEND_SETTLE_S": "0",
            "PANE_SEND_CHUNK_SETTLE_S": "0",
            "KEEPALIVE_LIMIT_MENU_SETTLE_S": "0",
            **env_extra,
        }

    def show(self, frame: str, *, on_submit: str = "", on_menu_enter: str = ""):
        (self.stub_dir / "frame").write_text(frame)
        (self.stub_dir / "typed").write_text("")
        (self.stub_dir / "on_submit").write_text(on_submit)
        (self.stub_dir / "on_menu_enter").write_text(on_menu_enter)

    def hook_record(self, hit_epoch: int, line: str = "You've hit your session limit"):
        (self.bot / "data" / ".usage-limit").write_text(f"{hit_epoch}\n{line}\n")

    def tick(self) -> subprocess.CompletedProcess:
        r = subprocess.run(
            ["bash", str(self.lib / "keepalive.sh"), str(self.bot)],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=120,
        )
        assert r.returncode == 0, r.stderr
        return r

    def keys(self) -> list[str]:
        p = self.stub_dir / "keys.log"
        return p.read_text().splitlines() if p.exists() else []

    def log(self) -> str:
        p = self.bot / "keepalive.log"
        return p.read_text() if p.exists() else ""

    def data(self, name: str) -> Path:
        return self.bot / "data" / name


@pytest.fixture
def rig(tmp_path):
    return lambda armed=True, **env: Rig(tmp_path, env, armed)


def test_missing_pane_keeps_unknown_telemetry_without_verifying_work(rig):
    r = rig()
    r.show("unrecognized")
    observed = r.stub_dir / "checked"
    with (r.lib / "runtime-admission.sh").open("a") as guard:
        guard.write('\nexec 8>>"$STUB_DIR/checked"\nCLAUDLOBBY_JOB_FD=8\n')
    (r.stub_dir / "refuse").write_text("1")
    r.tick()
    assert (r.bot / "data/.unknown").is_file()
    assert observed.read_text() == ""
    (r.stub_dir / "refuse").unlink()
    r.tick()
    assert observed.read_text().splitlines() == ["b1"]
    assert (r.stub_dir / "capture-target").read_text() == "=b1:"


def _past_reset():
    """A reset 10 minutes gone, seen first 15 minutes ago."""
    now = int(time.time())
    return now - 900, _clock(now - 600)


def _future_reset():
    now = int(time.time())
    return now - 60, _clock(now + 3600)


def _typed(keys: list[str]) -> str:
    return "".join(k[5:] for k in keys if k.startswith("TEXT "))


# --- the held frame is named, never IDLE --------------------------------------------


def test_a_held_frame_reads_limit_with_its_reset_not_idle(rig):
    r = rig(armed=False)
    hit, reset = _future_reset()
    r.show(_frame("held", reset))
    r.hook_record(hit)
    r.tick()
    assert f"LIMIT — held by a usage limit (session limit), resets {reset}" in r.log()
    assert not r.data(".idle").exists()
    first, reset_epoch, screen, _native, anchor = (
        r.data(".limit").read_text().split("\n")[0].split()
    )
    assert screen == "limit" and int(reset_epoch) > time.time()
    assert int(anchor) == hit
    assert r.keys() == []


def test_a_limit_above_a_suggestion_still_reads_limit(rig):
    """A box with only a suggestion is at rest once the turn has ended, and the limit is looked for after that."""
    r = rig(armed=False)
    hit, reset = _future_reset()
    held = _frame("held", reset)
    assert held.count("\n❯\xa0\n") == 1
    r.show(held.replace("\n❯\xa0\n", '\n❯\xa0Try "run the tests"\n'))
    r.hook_record(hit)
    r.data(".turn-ended").touch()
    r.tick()
    assert f"LIMIT — held by a usage limit (session limit), resets {reset}" in r.log()
    assert "IDLE" not in r.log() and not r.data(".idle").exists()
    assert r.keys() == []


def test_a_line_the_reader_did_not_know_under_the_limit_still_reads_limit(rig):
    """#2348: every production stop read IDLE with the hook's record in place.
    A line Claude Code draws under the limit line that #996 never measured
    ("Press ⏎ to continue after reset", live from 2.1.299 with a server flag
    on) made the reader call it the bot moving on."""
    r = rig(armed=False)
    hit, reset = _future_reset()
    r.show(_frame("press-to-continue", reset))
    r.hook_record(hit)
    r.tick()
    assert f"LIMIT — held by a usage limit (session limit), resets {reset}" in r.log()
    assert "IDLE" not in r.log() and not r.data(".idle").exists()


def test_an_idle_tick_names_a_record_the_pane_did_not_confirm(rig):
    """A record newer than the last tool call that the pane does not confirm
    (here a newer prompt under the limit line) reads IDLE, and the IDLE line
    says so, so a stop that is missed again names itself (#2348 left none)."""
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    stamp = datetime.datetime.fromtimestamp(hit, datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert (
        f"IDLE — at prompt; a usage-limit record from {stamp} is newer than the "
        "last tool call, but the pane shows no limit as its last word"
    ) in r.log()
    assert "LIMIT" not in r.log() and r.keys() == []


def test_a_limit_line_with_no_hook_record_is_not_a_limit(rig):
    """A bot that quotes a limit line writes no StopFailure record: IDLE as before."""
    r = rig()
    _hit, reset = _past_reset()
    r.show(_frame("held", reset))
    r.tick()
    assert "IDLE — at prompt" in r.log() and "LIMIT" not in r.log()
    assert r.data(".idle").exists() and not r.data(".limit").exists()
    assert r.keys() == []


def test_a_tool_call_after_the_hook_record_ends_the_limit(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("held", reset))
    r.hook_record(hit)
    marker = r.data(".last-tool-call")
    marker.touch()
    stamp = time.time() - 400  # older than the busy window, newer than the record
    os.utime(marker, (stamp, stamp))
    os.utime(r.data(".usage-limit"), (stamp - 100, stamp - 100))
    r.tick()
    assert "LIMIT" not in r.log() and r.keys() == []


# --- when: the reset decides ---------------------------------------------------------


def test_no_keys_before_the_reset(rig):
    r = rig()
    hit, reset = _future_reset()
    r.show(_frame("held", reset))
    r.hook_record(hit)
    r.tick()
    assert "resume due" in r.log()
    assert r.keys() == [] and not r.data(".limit-resumed").exists()


@pytest.mark.parametrize("value,grace", [("0120", 120), ("090", 90)])
def test_a_leading_zero_in_the_resume_grace_is_read_in_base_10(rig, value, grace):
    r = rig()
    conf = r.bot / "bot.conf"
    conf.write_text(conf.read_text().replace("GRACE_S=0\n", f"GRACE_S={value}\n"))
    hit, reset = _future_reset()
    r.show(_frame("held", reset))
    r.hook_record(hit)
    r.tick()
    due = int(r.data(".limit").read_text().split()[1]) + 60 + grace
    stamp = datetime.datetime.fromtimestamp(due, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert f"resume due {stamp}" in r.log()


def test_resume_off_sends_no_keys_after_the_reset(rig):
    r = rig(armed=False)
    hit, reset = _past_reset()
    r.show(_frame("held", reset))
    r.hook_record(hit)
    r.tick()
    assert "resume OFF here (KEEPALIVE_LIMIT_RESUME_ENABLED=1" in r.log()
    assert r.keys() == []


def test_after_the_reset_one_resume_prompt_is_submitted(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    keys = r.keys()
    assert _typed(keys).startswith(PROMPT_START), keys
    assert keys[-1] == "KEY Enter" and keys.count("KEY Enter") == 1, keys
    assert "outcome submitted" in r.log() and "menu none" in r.log()
    done_reset = r.data(".limit-resumed").read_text().split()[0]
    assert done_reset == r.data(".limit").read_text().split()[1]


def test_an_earlier_answer_ending_in_an_ellipsis_does_not_block_the_resume(rig):
    """Busy is read where classify_pane reads it, the last 10 lines. An answer
    higher up that ends in an ellipsis looks like a running turn's activity
    line, and read over the whole pane it would hold the resume off forever."""
    r = rig()
    hit, reset = _past_reset()
    held = _frame("held", reset).replace("❯ harness: say hello", "● Checking…\n\n❯ harness: say hello")
    r.show(held, on_submit=_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    assert _typed(r.keys()).startswith(PROMPT_START), r.log()


# --- one action per limit -------------------------------------------------------------


def test_one_action_per_limit(rig):
    """Resumed once, then held again by the same reset (it was not over after
    all): no second prompt, however many ticks see it."""
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    sent = r.keys()
    assert _typed(sent).startswith(PROMPT_START)
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(int(time.time()) - 300)
    r.tick()
    r.tick()
    assert r.keys() == sent
    assert "already resumed once for this reset, so no more keys" in r.log()


def test_a_new_limit_gets_its_own_action(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    first = len(r.keys())
    now = int(time.time())
    later = _clock(now - 120)
    r.show(_frame("held", later), on_submit=_frame("resumed", later))
    r.hook_record(now - 200)
    r.tick()
    assert _typed(r.keys()[first:]).startswith(PROMPT_START)


def test_a_second_hit_after_the_reset_keeps_the_reset_its_hold_first_read(rig):
    """The limit was not over after all: the resumed turn hits it again, and
    Claude Code prints the same reset, now 19 minutes behind the new hit. That hit
    rewrites the hook record; read from it, the reset is tomorrow's, with no page
    for a day (#2222 review). The hold keeps the epoch it first read that reset
    at, so it is the same reset: no second action, and the page stays due."""
    r = rig()
    now = int(time.time())
    reset = _clock(now - 1200)
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(now - 1500)
    r.tick()
    sent = r.keys()
    assert _typed(sent).startswith(PROMPT_START)
    first_reset = r.data(".limit").read_text().split()[1]
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(now - 60)
    r.tick()
    assert r.keys() == sent
    assert r.data(".limit").read_text().split()[1] == first_reset
    assert "already resumed once for this reset, so no more keys" in r.log()


def test_a_second_hit_with_another_reset_reads_it_from_its_own_hit(rig):
    """A hit after the reset that prints another reset (a weekly limit, say,
    23 h 52 m ahead) is read from its own hit, never from the hold's first: from
    there it reads a day early, and the bot is prompted while the new limit holds."""
    r = rig()
    now = int(time.time())
    reset = _clock(now - 1200)
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(now - 1500)
    r.tick()
    sent = r.keys()
    assert _typed(sent).startswith(PROMPT_START)
    later = _clock(now - 60 + 86400 - 480)
    r.show(_frame("held", later), on_submit=_frame("resumed", later))
    r.hook_record(now - 60)
    r.tick()
    assert r.keys() == sent
    assert int(r.data(".limit").read_text().split()[1]) > now + 86400 - 600


def test_a_second_hit_naming_another_limit_reads_it_from_its_own_hit(rig):
    """The same reset text under another limit's name is that limit's reset,
    read from its own hit, never from the hold's first."""
    r = rig(armed=False)
    now = int(time.time())
    reset = _clock(now - 1200)
    r.show(_frame("held", reset))
    r.hook_record(now - 1500)
    r.tick()
    assert int(r.data(".limit").read_text().split()[1]) < now
    r.show(_frame("held", reset).replace("session limit", "weekly limit"))
    r.hook_record(now - 60, "You've hit your weekly limit")
    r.tick()
    assert int(r.data(".limit").read_text().split()[1]) > now


def test_a_stale_hold_lends_no_epoch(rig):
    """data/.limit is the hold's only while keepalive re-stamps it (fleet-pulse
    reads one older than 300 s as no hold). A stale one is an earlier hold's, so a
    new hit is read from its own epoch even when it prints the same reset text."""
    r = rig(armed=False)
    now = int(time.time())
    reset = _clock(now - 1200)
    r.show(_frame("held", reset))
    r.hook_record(now - 1500)
    r.tick()
    limit = r.data(".limit")
    assert int(limit.read_text().split()[1]) < now
    os.utime(limit, (now - 400, now - 400))
    r.hook_record(now - 60)
    r.tick()
    assert int(limit.read_text().split()[1]) > now


# --- the menu: the wait option by its label, never credits, nothing else --------------


def test_the_menu_gets_one_enter_on_the_wait_label_then_the_prompt(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(
        _frame("menu", reset),
        on_menu_enter=_frame("menu-closed", reset),
        on_submit=_frame("resumed", reset),
    )
    r.hook_record(hit)
    r.tick()
    keys = r.keys()
    assert keys[0] == "KEY Enter", keys  # the menu's wait option
    assert _typed(keys).startswith(PROMPT_START)
    assert keys.count("KEY Enter") == 2, keys  # the option, then the prompt
    assert "menu confirmed, outcome submitted" in r.log()


def test_the_spend_limit_menus_wait_option_gets_the_same_one_enter(rig):
    """#2339: at a monthly spend limit the option is called "Wait for limit to reset"."""
    r = rig()
    hit, reset = _past_reset()
    r.show(
        _menu(reset, ["     1. Adjust monthly spend limit", "   ❯ 2. Wait for limit to reset"]),
        on_menu_enter=_frame("menu-closed", reset),
        on_submit=_frame("resumed", reset),
    )
    r.hook_record(hit)
    r.tick()
    keys = r.keys()
    assert keys[0] == "KEY Enter", keys  # the menu's wait option
    assert _typed(keys).startswith(PROMPT_START)
    assert keys.count("KEY Enter") == 2, keys  # the option, then the prompt


def _menu(reset: str, options: list[str]) -> str:
    lines = _frame("menu", reset).split("\n")
    start = next(i for i, l in enumerate(lines) if "1. Stop and wait" in l)
    end = next(i for i, l in enumerate(lines) if "Enter to confirm" in l) - 1
    return "\n".join(lines[:start] + options + lines[end:])


@pytest.mark.parametrize("wait", ["Stop and wait for limit to reset", "Wait for limit to reset"])
def test_credits_are_never_chosen(rig, wait):
    """A server flag puts the credits options first, where the pointer starts.
    Enter there would choose credits, so no key at all."""
    r = rig()
    hit, reset = _past_reset()
    r.show(
        _menu(
            reset,
            [
                "   ❯ 1. Switch to usage credits",
                f"     2. {wait}",
                "     3. Upgrade your plan",
            ],
        )
    )
    r.hook_record(hit)
    r.tick()
    r.tick()
    assert r.keys() == []
    assert "the usage-limit menu's pointer is not on its wait option" in r.log()
    assert "no keys" in r.log()
    assert not r.data(".limit-resumed").exists()


def test_another_menu_gets_no_keys(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(
        _frame("menu", reset).replace(
            "What do you want to do?", "Do you want to proceed?"
        )
    )
    r.hook_record(hit)
    r.tick()
    assert r.keys() == []
    assert "a dialog other than the usage-limit menu holds the screen" in r.log()


def test_a_menu_without_the_exact_wait_label_gets_no_keys(rig):
    r = rig()
    hit, reset = _past_reset()
    r.show(_menu(reset, ["   ❯ 1. Stop", "     2. Switch to usage credits"]))
    r.hook_record(hit)
    r.tick()
    assert r.keys() == []


def test_a_box_holding_text_gets_no_keys(rig):
    """keepalive reads a held box as HELD first, so LIMIT never types into it."""
    r = rig()
    hit, reset = _past_reset()
    r.show(_frame("held", reset))
    (r.stub_dir / "typed").write_text("a half-typed message")
    r.hook_record(hit)
    r.tick()
    assert r.keys() == []
    assert "HELD" in r.log() and "LIMIT" not in r.log()


# --- the record on the plane ------------------------------------------------------------


def test_the_resume_is_a_plane_event_and_the_tick_a_limit_sample(
    tmp_path, scratch_plane_env
):
    from tests.conftest import read_fleet_events
    from tests.conftest import replay_staged
    from tests.test_plane_keepalive_door import _samples

    r = Rig(tmp_path, {}, armed=True)
    (tmp_path / "state" / "plane").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "plane" / "capture.json").write_text('{"*": "full"}')
    r.env.update(scratch_plane_env(tmp_path, initialize=True))
    hit, reset = _past_reset()
    r.show(_frame("held", reset), on_submit=_frame("resumed", reset))
    r.hook_record(hit)
    r.tick()
    deadline = time.monotonic() + 20
    rows: list[dict] = []
    while time.monotonic() < deadline:
        # The heartbeat emit is backgrounded, so a batch can be staged after
        # the replay: replay and read again until a read sees no staged batch.
        replay_staged(tmp_path)
        try:
            text = read_fleet_events(tmp_path, allow_absent=True)
        except AssertionError:
            time.sleep(0.2)
            continue
        rows = [json.loads(l) for l in text.splitlines()]
        if any(row.get("type") == "keepalive_limit_resume" for row in rows):
            break
        time.sleep(0.2)
    event = next(row for row in rows if row.get("type") == "keepalive_limit_resume")
    assert event["source"] == "keepalive" and event["bot"] == "b1"
    assert event["data"]["outcome"] == "submitted" and event["data"]["menu"] == "none"
    assert event["data"]["reset"] == reset and event["data"]["limit"] == "session limit"
    samples = []
    while time.monotonic() < deadline and not samples:
        samples = [s for s in _samples(tmp_path) if s["metric"] == "bot.heartbeat"]
        time.sleep(0.2)
    assert json.loads(samples[0]["value"])["state"] == "LIMIT"
