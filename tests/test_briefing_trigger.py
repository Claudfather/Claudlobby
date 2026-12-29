"""Python-wrapped bash test for claudlobby/_runtime_scripts/briefing-trigger.sh (#627 P3).

The composed per-(bot,slot) briefing timer runs
``briefing-trigger.sh <fleet> <bot> <slot>``; it must deliver ``/briefing <slot>``
to the bot's own session via the slash-aware dispatch.sh, defer
(``briefing_deferred``) when the bot is busy, its session is absent or its input
box holds text or a menu (#3606), and retry at its next idle check inside the
window, emit the right fleet event in each case, and send exactly one
``briefing_missed`` FLEET NOTICE for a slot that is missed (#1826).

The unit tests steer failures with stub helpers. The harness runs the shipped
trigger and dispatch against worker and manager input boxes and a private Plane.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
TRIGGER = REPO / "claudlobby/_runtime_scripts" / "briefing-trigger.sh"
LIB_COMMON = REPO / "claudlobby/_runtime_scripts" / "lib-common.sh"

# Stub lib-common: every helper briefing-trigger.sh sources, reduced to a
# controllable no-tmux shim. Return codes are driven by env so each test steers
# the busy / session-alive / dispatch-result branches.
STUB_LIB_COMMON = """\
#!/bin/bash
install_error_trap() { :; }
resolve_bots_dir() { printf '%s' "$FAKE_BOTS_DIR"; }
setup_log_dir() { mkdir -p "$(dirname "$1")" 2>/dev/null || true; }
ts_iso() { printf '%s' "2026-07-16T00:00:00Z"; }
tmux_socket_for_bot() { printf '%s' "fakesock"; }
check_tmux_session() { return "${STUB_SESSION_RC:-0}"; }
# $BUSY_ONCE: busy at the first check, which deletes it, and idle after.
bot_is_busy() { rm "${BUSY_ONCE:-}" 2>/dev/null && return 0; return "${STUB_BUSY_RC:-1}"; }
# What the pane shows: $PANE_ONCE's text at the first look, which deletes it, and
# $PANE after that, or an empty input box. "held", "menu", "unreadable" (the look
# fails) and "blank" (it reads nothing) stand for the states a slot waits for.
pane_capture() {
    local shown=${PANE:-'❯ '}
    if [ -e "${PANE_ONCE:-}" ]; then shown=$(cat "$PANE_ONCE"); rm "$PANE_ONCE"; fi
    case "$shown" in unreadable) return 1 ;; blank) ;; *) printf '%s' "$shown" ;; esac
}
pane_is_held() { [ "$1" = held ]; }
pane_box_end_held() { return 1; }
pane_is_menu() { [ "$1" = menu ]; }
# $SLEEPS_CAPTURE: the retry loop's sleeps are written down instead of slept.
if [ -n "${SLEEPS_CAPTURE:-}" ]; then sleep() { printf '%s\\n' "$1" >> "$SLEEPS_CAPTURE"; }; fi
emit_fleet_event() { printf '%s\\n' "$1" >> "$EVENTS_CAPTURE"; }
emit_fleet_notice() { printf '%s\\t%s\\t%s\\t%s\\n' "$1" "$2" "$3" "${*:4}" >> "$NOTICES_CAPTURE"; }
# chunk P fold: briefing-trigger.sh now sources these three from lib-common —
# _read_wire_out (called unconditionally; the real one no-ops on an empty path),
# and safe_mktemp / _wire_frag (reached only when PLANE_ARMED=1). Stubbed so the
# stub stays "every helper the script sources," matching the real contract.
_read_wire_out() { PLANE_WIRE_SHA256=""; PLANE_WIRE_BYTES=""; }
safe_mktemp() { mktemp; }
_wire_frag() { :; }
"""

# Stub dispatch.sh: capture <session>\\t<message>, exit with the steered code.
STUB_DISPATCH = """\
#!/bin/bash
printf '%s\\t%s' "$1" "$2" > "$DISPATCH_CAPTURE"
exit "${STUB_DISPATCH_RC:-0}"
"""


def _run(
    tmp_path: Path, *, env_extra: dict, bot_dir: bool = True, skill: bool = True
) -> tuple[int, str, str]:
    libdir = tmp_path / "lib"
    libdir.mkdir(exist_ok=True)
    # Keep the real scalar predicate and its shared resolution dependencies.
    # Extracting only the wrapper would turn every capability check into an
    # unbound-variable failure before the briefing control flow runs.
    source = LIB_COMMON.read_text()
    real = []
    for name in ("_session_plugin_paths", "_session_command_resolve", "session_command_status"):
        function = re.search(rf"^{name}\(\) \{{.*?^\}}\n", source, re.S | re.M)
        assert function is not None, f"missing shared capability helper: {name}"
        real.append(function.group(0))
    (libdir / "lib-common.sh").write_text(STUB_LIB_COMMON + "\n".join(real))
    dispatch = libdir / "dispatch.sh"
    dispatch.write_text(STUB_DISPATCH)
    dispatch.chmod(0o755)
    (libdir / "briefing-trigger.sh").write_text(TRIGGER.read_text())

    bots_dir = tmp_path / "bots"
    bots_dir.mkdir(exist_ok=True)
    if bot_dir:
        (bots_dir / "worker").mkdir(exist_ok=True)
        if skill:
            # The link generate composes for bots.<bot>.skills: [briefing].
            (bots_dir / "worker" / ".claude" / "skills" / "briefing").mkdir(
                parents=True, exist_ok=True
            )

    env = {
        **os.environ,
        "FAKE_BOTS_DIR": str(bots_dir),
        "DISPATCH_CAPTURE": str(tmp_path / "dispatch_capture"),
        "EVENTS_CAPTURE": str(tmp_path / "events_capture"),
        "NOTICES_CAPTURE": str(tmp_path / "notices_capture"),
        "BRIEFING_TRIGGER_LOG": str(tmp_path / "trigger.log"),
        **env_extra,
    }
    proc = subprocess.run(
        ["bash", str(libdir / "briefing-trigger.sh"), "test-fleet", "worker", "morning"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,  # a retry loop that never ends fails here instead of hanging
    )
    return proc.returncode, proc.stdout, proc.stderr


def _events(tmp_path: Path) -> list[str]:
    f = tmp_path / "events_capture"
    return f.read_text().split() if f.exists() else []


def _notices(tmp_path: Path) -> list[list[str]]:
    """Each emit_fleet_notice call as [bots_dir, event_type, message, bots]."""
    f = tmp_path / "notices_capture"
    return [ln.split("\t") for ln in f.read_text().splitlines()] if f.exists() else []


def _assert_one_missed_notice(tmp_path: Path, reason: str) -> None:
    # The fleet's bots dir is what routes the notice to the fleet's manager.
    assert _notices(tmp_path) == [
        [str(tmp_path / "bots"), "briefing_missed", f"worker morning ({reason})", "worker"]
    ]


def _dispatched(tmp_path: Path) -> str:
    f = tmp_path / "dispatch_capture"
    return f.read_text() if f.exists() else ""


def test_dispatches_slash_briefing_when_idle(tmp_path):
    rc, _out, err = _run(
        tmp_path, env_extra={"STUB_SESSION_RC": "0", "STUB_BUSY_RC": "1"}
    )
    assert rc == 0, err
    session, message = _dispatched(tmp_path).split("\t")
    assert session == "worker"
    assert message == "/briefing morning"  # bare slash — dispatch.sh keeps it bare
    assert _events(tmp_path) == ["briefing_dispatched"]
    assert _notices(tmp_path) == []


def test_a_deferred_slot_is_sent_at_the_bots_next_idle_check(tmp_path):
    busy_once = tmp_path / "busy_once"
    busy_once.touch()
    rc, _out, err = _run(
        tmp_path,
        env_extra={
            "BUSY_ONCE": str(busy_once),
            "BRIEFING_RETRY_WINDOW_S": "30",
            "BRIEFING_RETRY_POLL_S": "1",
        },
    )
    assert rc == 0, err
    assert _dispatched(tmp_path) == "worker\t/briefing morning"
    assert _events(tmp_path) == ["briefing_deferred", "briefing_dispatched"]
    assert _notices(tmp_path) == []


@pytest.mark.parametrize("shown, reason", [("held", "input_held"), ("menu", "menu_open"),
                                           ("unreadable", "pane_unreadable"), ("blank", "pane_unreadable")])
def test_a_slot_waits_until_the_pane_shows_a_clear_box(tmp_path, shown, reason):
    """#3606. The first look finds text or a menu, or it cannot read the pane, and the next one finds a clear box."""
    once = tmp_path / "pane_once"
    once.write_text(shown)
    rc, _out, err = _run(
        tmp_path,
        env_extra={
            "PANE_ONCE": str(once),
            "BRIEFING_RETRY_WINDOW_S": "30",
            "BRIEFING_RETRY_POLL_S": "1",
        },
    )
    assert rc == 0, err
    assert f"DEFER worker/morning — {reason};" in (tmp_path / "trigger.log").read_text()
    assert _dispatched(tmp_path) == "worker\t/briefing morning"
    assert _events(tmp_path) == ["briefing_deferred", "briefing_dispatched"]
    assert _notices(tmp_path) == []


@pytest.mark.parametrize(
    "env, reason",
    [
        ({"STUB_BUSY_RC": "0"}, "bot_busy"),
        ({"STUB_SESSION_RC": "1"}, "session_absent"),
        ({"PANE": "held"}, "input_held"),
        ({"PANE": "menu"}, "menu_open"),
        ({"PANE": "unreadable"}, "pane_unreadable"),
        ({"PANE": "blank"}, "pane_unreadable"),
    ],
)
def test_a_slot_deferred_through_the_whole_window_is_noticed_once(tmp_path, env, reason):
    rc, _out, err = _run(
        tmp_path,
        env_extra={
            **env,
            "BRIEFING_RETRY_WINDOW_S": "2",
            "BRIEFING_RETRY_POLL_S": "1",
        },
    )
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""  # never sent into a busy or absent pane
    assert _events(tmp_path) == ["briefing_deferred", "briefing_failed"]
    _assert_one_missed_notice(tmp_path, reason)


@pytest.mark.parametrize(
    "window, poll, tries",
    [("0120", "30", 4), ("090", "30", 3), ("600", "0120", 5), ("600", "090", 6)],
)
def test_a_leading_zero_in_the_retry_times_is_read_in_base_10(tmp_path, window, poll, tries):
    sleeps = tmp_path / "sleeps"
    rc, _out, err = _run(
        tmp_path,
        env_extra={
            "STUB_BUSY_RC": "0",
            "SLEEPS_CAPTURE": str(sleeps),
            "BRIEFING_RETRY_WINDOW_S": window,
            "BRIEFING_RETRY_POLL_S": poll,
        },
    )
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""  # not sent into the busy pane
    assert _events(tmp_path) == ["briefing_deferred", "briefing_failed"]
    assert sleeps.read_text().split() == [str(int(poll))] * tries


def test_a_failed_dispatch_is_noticed_once(tmp_path):
    rc, _out, _err = _run(
        tmp_path,
        env_extra={
            "STUB_SESSION_RC": "0",
            "STUB_BUSY_RC": "1",
            "STUB_DISPATCH_RC": "1",
        },
    )
    assert rc != 0
    assert _events(tmp_path) == ["briefing_failed"]
    _assert_one_missed_notice(tmp_path, "dispatch_failed")


def test_a_missing_bot_dir_is_noticed_once(tmp_path):
    rc, _out, err = _run(tmp_path, env_extra={}, bot_dir=False)
    assert rc == 0, err
    assert _dispatched(tmp_path) == ""
    _assert_one_missed_notice(tmp_path, "bot_dir_absent")


def test_refuses_and_fails_loud_when_the_briefing_skill_is_not_composed(tmp_path):
    # #1819: see the check in briefing-trigger.sh.
    rc, _out, err = _run(
        tmp_path, env_extra={"STUB_SESSION_RC": "0", "STUB_BUSY_RC": "1"}, skill=False
    )
    assert rc != 0
    assert _dispatched(tmp_path) == ""
    assert _events(tmp_path) == ["briefing_failed"]
    assert "no briefing skill composed" in err


def test_a_skill_absent_refusal_is_noticed_once(tmp_path):
    # A send refused for want of the skill is a terminal miss like the others:
    # without the page, a lost link reads as silence until someone looks.
    rc, _out, err = _run(
        tmp_path, env_extra={"STUB_SESSION_RC": "0", "STUB_BUSY_RC": "1"}, skill=False
    )
    assert rc != 0, err
    _assert_one_missed_notice(tmp_path, "skill_absent")


def test_briefing_instructions_read_and_render_the_configured_sections():
    skill = (REPO / "library/skills/briefing/SKILL.md").read_text()
    instructions = skill.partition("\n## Instructions\n")[2].partition("\n## ")[0]
    assert "BRIEFING_SECTIONS_<SLOT>" in instructions
    assert "configured section" in instructions.lower()


@pytest.mark.harness
@pytest.mark.parametrize("case", ["idle", "busy", "retry", "held", "missing-skill"])
def test_briefing_reaches_the_worker_or_pages_the_manager_once(tmp_path, scratch_plane_env, case):
    """#627. Compare each committed outcome with what Enter actually submitted. In "held" the box
    holds text nobody submitted until the trigger has looked once (#3606)."""
    from tests.conftest import constructed_env, read_fleet_events
    from tests.test_plane_events_door import _serving
    from tests.test_vault_sync import _manager_box

    sockets = scratch_plane_env.socket_dir()
    with (_manager_box(tmp_path, sockets, "f", "mgr", tmp_path / "vault") as notices,
          _manager_box(tmp_path, sockets, "f", "worker", tmp_path / "vault") as submitted,
          _serving(tmp_path, scratch_plane_env) as socket):
        bot = tmp_path / "local/f/runtime/bots/worker"
        (bot / "bot.conf").write_text(
            "BOT_ID=worker\nFLEET_NAME=f\nTMUX_SOCKET=worker\nMANAGER_TMUX=mgr\nMANAGER_TMUX_SOCKET=mgr\n")
        if case != "missing-skill":
            shutil.copytree(REPO / "library/skills/briefing", bot / ".claude/skills/briefing")
        marker = bot / "data/.last-tool-call"
        marker.parent.mkdir()
        if case in ("busy", "retry"):
            marker.touch()
        env = constructed_env(TMUX_TMPDIR=sockets, FLEET_NAME="f", BRIEFING_RETRY_POLL_S=1,
                              BRIEFING_RETRY_WINDOW_S=20 if case in ("retry", "held") else 2,
                              **scratch_plane_env(tmp_path, socket=socket))

        def keys(*names):
            subprocess.run(["tmux", "-L", "worker", "send-keys", "-t", "worker", *names],
                           env=env, check=True, timeout=10)

        if case == "held":
            keys("-l", "draft")
            deadline = time.monotonic() + 10
            while "> draft" not in subprocess.check_output(
                    ["tmux", "-L", "worker", "capture-pane", "-p", "-t", "worker"],
                    env=env, text=True, timeout=10):
                assert time.monotonic() < deadline, "the box never showed the draft"
                time.sleep(0.05)
        run = subprocess.Popen(["bash", TRIGGER, "f", "worker", "morning"], env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if case in ("retry", "held"):
                # Release only after the trigger saw the busy marker, or the draft.
                log = bot / "logs/briefing-trigger.log"
                deadline = time.monotonic() + 15
                while run.poll() is None and time.monotonic() < deadline and not (
                        log.exists() and "DEFER " in log.read_text()):
                    time.sleep(0.05)
                assert log.exists() and "DEFER " in log.read_text(), "trigger never deferred"
                if case == "held":
                    keys("Enter")  # an operator submits the draft, and the box is clear
                else:
                    marker.unlink()
            _, err = run.communicate(timeout=60)
        finally:
            if run.poll() is None:
                run.kill()
                run.communicate()
        assert run.returncode == (1 if case == "missing-skill" else 0), err
        pane = subprocess.check_output(["tmux", "-L", "worker", "capture-pane", "-p", "-t", "worker"],
                                       env=env, text=True, timeout=10)

    expected = []
    if case in ("busy", "retry"):
        expected.append(("worker", "briefing_deferred", "bot_busy"))
    if case == "held":
        expected.append(("worker", "briefing_deferred", "input_held"))
    if case in ("idle", "retry", "held"):
        expected.append(("worker", "briefing_dispatched", "ok"))
        assert re.fullmatch(("draft\n" if case == "held" else "")
                            + r"/briefing morning ⟦plane:msg_[0-9a-f]{32}⟧\n", submitted.read_text())
        assert notices.read_text() == ""
    else:
        reason = "bot_busy" if case == "busy" else "skill_absent"
        message = f"worker morning ({reason})"
        expected.extend([("worker", "briefing_failed", reason), ("fleet", "briefing_missed", message)])
        assert submitted.read_text() == "" and "/briefing" not in pane
        assert notices.read_text().splitlines() == [f"[FLEET-NOTICE] briefing_missed: {message}"]
    events = [json.loads(line) for line in read_fleet_events(tmp_path).splitlines()]
    assert all(e["data"].get("bots") == ["worker"] for e in events if e["type"] == "briefing_missed")
    assert [(e["bot"], e["type"], e["data"]["reason"])
            for e in events if e["type"].startswith("briefing_")] == expected
