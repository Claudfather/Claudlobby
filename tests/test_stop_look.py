"""The look a stop takes at a bot before it stops it (bot_operations._stop_look).

The turn marks decide and the screen only adds a reason to wait, so every screen of a bot doing
nothing must read `none`: a stop that waited on one would never end. A tmux stand-in on PATH shows
the screens under tests/fixtures/pane-states, which were taken from real sessions.
"""
from pathlib import Path
import os
import subprocess
import time

import pytest

from tests.conftest import constructed_env

REPO = Path(__file__).resolve().parents[1]
NATIVE = REPO / "claudlobby/_runtime_scripts"
SCREENS = REPO / "tests/fixtures/pane-states"
RULE = "─" * 40
LABEL = "com.example.worker"

TMUX = r"""#!/bin/bash
case " $* " in
    *" has-session "*) [ -z "$TMUX_SAYS" ] || { printf '%s\n' "$TMUX_SAYS" >&2; exit 1; } ;;
    *" capture-pane "*) [ -f "$SCREEN" ] || exit 1; cat "$SCREEN" ;;
    *" display-message "*) echo '0 0' ;;
    *" send-keys "*) echo "$*" >> "$SCREEN.sent" ;;
    *" list-panes "*) printf '100\n' ;;
esac
"""

PS = r"""#!/bin/bash
case " $* " in *args=*) cat "$PS_DIR/args" ;; *) cat "$PS_DIR/comm" ;; esac
"""


def _screen(footer, box="❯\u00a0"):
    return "\n".join(["● Done.", "", RULE, box, RULE, f"  {footer}"]) + "\n"


@pytest.fixture
def look(tmp_path, monkeypatch):
    """Look at a bot whose last turn ended ten minutes ago, unless ``marks`` say otherwise."""
    from types import SimpleNamespace

    from claudlobby.bot_operations import Adapter, _stop_look

    stubs, bot = tmp_path / "bin", tmp_path / "bot"
    stubs.mkdir()
    for name, text in (("tmux", TMUX), ("ps", PS)):
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    (bot / "data").mkdir(parents=True)
    (bot / "bot.conf").write_text(f"BOT_SERVICE={LABEL}\nFLEET_NAME=example\n")
    (tmp_path / "args").write_text("")
    (tmp_path / "comm").write_text("")

    def run(screen=None, marks={".turn-ended": 600}, says="", agent_cli="claude", **env):
        for name, age in marks.items():
            (bot / "data" / name).touch()
            os.utime(bot / "data" / name, (time.time() - age,) * 2)
        if screen is not None:
            (tmp_path / "screen").write_text(screen)
        with monkeypatch.context() as patch:
            patch.setenv("PATH", f"{stubs}:{os.environ['PATH']}")
            patch.setenv("SCREEN", str(tmp_path / "screen"))
            patch.setenv("TMUX_SAYS", says)
            patch.setenv("PS_DIR", str(tmp_path))
            for key, value in env.items():
                patch.setenv(key, value)
            spec = SimpleNamespace(bot_dir=bot, label=LABEL, environment={"TMUX_TMPDIR": str(tmp_path)})
            fleet = SimpleNamespace(name="example", bots={bot.name: SimpleNamespace(agent_cli=agent_cli)})
            reason, name = _stop_look(tmp_path, fleet, spec, Adapter())
            return reason + "\t" + (name or "") if reason == "background_command" else reason or "none"
    run.dir = tmp_path
    return run


@pytest.mark.parametrize("name", [
    "compact-compacted-idle", "compact-idle-before-turn", "compact-turn-end-b-idle", "compact-delivery-a-idle",
    "idle-chevron", "idle-placeholder", "idle-prompt", "idle-remote-control", "idle-resend-placeholder",
    "input-clean-submit", "input-placeholder-hint", "signed-out-idle", "usage-limit-held", "usage-limit-menu",
    "usage-limit-menu-closed", "usage-limit-press-to-continue", "usage-limit-native-armed"])
def test_a_bot_doing_nothing_never_keeps_a_stop_waiting(look, name):
    assert look((SCREENS / f"{name}.txt").read_text()) == "none"


@pytest.mark.parametrize("name, waits", [
    ("compact-running-turn", "step"), ("compact-running-four-subagents", "step"), ("busy-spinner", "step"),
    ("hooks-running-turn", "step"), ("thinking-turn", "step"), ("compact-turn-end-a-busy", "step"),
    ("compact-compacting", "compaction"), ("compact-compacting-typed-text", "compaction"),
    ("compact-held-box", "unsent_message"), ("input-typed-unsubmitted", "unsent_message"),
    ("unknown-blank", "unreadable_screen")])
def test_each_sign_on_the_screen_alone_keeps_it_waiting(look, name, waits):
    assert look((SCREENS / f"{name}.txt").read_text()) == waits


@pytest.mark.parametrize("body, status, waits", [
    ("\x1b[2mAsk Codex to do anything\x1b[0m", "Worked for 10s", "none"),
    ("Ask Codex to do anything", "", "unsent_message"),
    ("typed draft\n  second line", "", "unsent_message"),
    ("\x1b[2mAsk Codex to do anything\x1b[0m", "• Working (2s • esc to interrupt)", "step"),
    ("\x1b[2mAsk Codex to do anything\x1b[0m", "Resuming session…", "unreadable_screen"),
])
def test_codex_stop_distinguishes_a_dim_hint_from_an_unsent_draft(look, body, status, waits):
    # The same words are a draft unless the installed CLI has styled them as its hint.
    screen = (f"{status}\n{RULE}\n\x1b[1m›\x1b[0m {body}\n{RULE}\n"
              "  session · model low\n  ↩ for agents · ? for shortcuts\n")
    assert look(screen, agent_cli="codex", KEEPALIVE_BUSY_PATTERNS="session") == waits


def test_codex_stop_preserves_activity_and_rejects_incomplete_screens(look):
    screen = _screen("session · model low\n  ? for shortcuts", box="› \x1b[2mAsk Codex to do anything\x1b[0m")
    assert look(screen.replace("model low", "1 background command"), agent_cli="codex") == "background_command\t"
    assert look(_screen(""), agent_cli="codex") == "unreadable_screen"
    assert look(screen, agent_cli="unknown") == "unreadable_screen"
    assert look(screen, marks={".turn-open": 0}, agent_cli="codex") == "step"


def test_a_queued_message_keeps_it_waiting(look):
    assert look(_screen("⏵⏵ auto mode on", box="❯ Press up to edit queued messages")) == "queued_message"


def test_an_activity_line_named_by_its_task_is_a_step(look):
    assert look("✻ Fixing the flaky tests… (12s · ↓ 1k tokens)\n" + _screen("")) == "step"
    assert look("● I looked at the tests… (more tomorrow)\n" + _screen("")) == "none"


def test_a_custom_busy_marker_keeps_a_stop_waiting(look):
    frame = "Building 42\n" + _screen("")
    assert look(frame) == "none"
    assert look(frame, KEEPALIVE_BUSY_PATTERNS="^Building [[:digit:]]+$") == "step"


def test_an_open_turn_is_a_step_whatever_the_screen_shows(look):
    menu = (SCREENS / "compact-question-menu.txt").read_text()
    assert look(menu, marks={".turn-open": 0}) == "step"


def test_a_screen_that_cannot_be_read_keeps_it_waiting(look):
    assert look(None) == "unreadable_screen"
    assert look(_screen(""), says="error connecting to /x (Permission denied)") == "unreadable_screen"


@pytest.mark.parametrize("says", ["no server running on /x", "can't find session: worker",
                                  "error connecting to /x (No such file or directory)"])
def test_a_session_that_is_gone_runs_nothing_even_with_a_turn_left_open(look, says):
    assert look(None, marks={".turn-open": 0}, says=says) == "none"


def test_a_turn_that_only_just_ended_is_given_its_moment(look):
    """A message queued behind it starts its own turn a moment later."""
    started = time.monotonic()
    assert look(_screen(""), marks={".turn-ended": 0}, COMPACT_TURN_SETTLE_S="2") == "none"
    assert time.monotonic() - started > 1


@pytest.mark.parametrize("settle, ago", [("0120", 100), ("090", 60)])
def test_a_leading_zero_in_the_settle_time_is_read_in_base_10(look, settle, ago, monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    assert look(_screen(""), marks={".turn-ended": ago}, COMPACT_TURN_SETTLE_S=settle) == "none"
    assert slept, "no wait for the turn that had just ended"
    assert 0 < slept[0] <= int(settle) - ago


def test_a_background_command_is_named_by_its_program_and_never_by_its_arguments(look):
    (look.dir / "args").write_text(
        "  100     1 bash start-bot.sh\n  101   100 claude --resume x\n"
        "  102   101 /bin/zsh -c source /home/x/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'npm run dev'\n"
        "  103   102 npm run dev --token hunter2\n  104   103 node server.js\n  105   101 node mcp.js\n")
    comm = "  100 bash\n  101 claude\n  102 /bin/zsh\n  103 npm run dev --token hunter2\n  104 node\n  105 node\n"
    (look.dir / "comm").write_text(comm)
    assert look(_screen("⏵⏵ auto mode on · 1 shell")) == "background_command\tnpm"
    for title in ("/opt/app/server --token ab/hunter2", "/opt/my app/hunter2", "bin/server --token ab/hunter2"):
        (look.dir / "comm").write_text(comm.replace("npm run dev --token hunter2", title))
        assert look(_screen("⏵⏵ auto mode on · 1 shell")) == (
            "background_command\t" + ("" if title.startswith("/") else "server"))
    # Two programs are not one name, and a helper has none.
    (look.dir / "args").write_text((look.dir / "args").read_text() + "  106   102 sleep 60\n")
    (look.dir / "comm").write_text(comm + "  106 /bin/sleep\n")
    assert look(_screen("⏵⏵ auto mode on · 1 shell")) == "background_command\t"
    assert look(_screen("⏵⏵ auto mode on · 2 background tasks")) == "background_command\t"


MODE = "⏵⏵ auto mode on (shift+tab to cycle)"


@pytest.mark.parametrize("footer, waits", [
    (f"{MODE} · ← 1 agent", "none"), (f"{MODE} · ← 12 agents", "none"), (f"{MODE} · ← 99+ agents", "none"),
    (f"{MODE} · ← 2 done", "none"),
    (f"{MODE} · 1 agent", "background_command\t"),
    (f"{MODE} · 1 shell · ← 1 agent", "background_command\t"),
    (f"{MODE} · ← 1 agent · 1 shell", "background_command\t"),
    (f"{MODE} · 2 agents · ← 2 agents", "background_command\t")])
def test_other_sessions_that_wait_for_their_person_never_keep_a_stop_waiting(look, footer, waits):
    """The item with the left arrow counts the background sessions of the whole login (Claude Code's page "agent view")."""
    assert look(_screen(footer)) == waits


def test_a_count_in_the_answer_or_in_a_hint_is_no_background_command(look):
    assert look("● 2 tasks are left.\n" + _screen("⏵⏵ auto mode on", box='❯ Try "run 3 tasks"')) == "none"


def _send(tmp_path, *, accepted=""):
    (tmp_path / "screen.sent").unlink(missing_ok=True)
    return subprocess.run(
        ["/bin/bash", "-c", '. "$1/lib-common.sh"; '
         f'pane_send_verified {LABEL} worker hello', "send", str(NATIVE)],
        env=constructed_env(CLAUDLOBBY_ROOT=str(tmp_path),
                            TMUX_BIN=str(tmp_path / "tmux"), SCREEN=str(tmp_path / "screen"),
                            PANE_SEND_SHOWN_TICKS="0",
                            PANE_SEND_ACCEPTED=accepted),
        capture_output=True, text=True, timeout=20)


def test_a_stopping_bot_takes_no_new_message_and_the_sender_is_told_why(tmp_path):
    from claudlobby.message_transport import _REFUSALS

    requests = tmp_path / "state/stop-requests"
    requests.mkdir(parents=True)
    (tmp_path / "tmux").write_text(TMUX)
    (tmp_path / "tmux").chmod(0o755)
    (tmp_path / "screen").write_text(_screen("⏵⏵ auto mode on"))
    sent = tmp_path / "screen.sent"
    _send(tmp_path)
    assert "hello" in sent.read_text()
    (requests / f"{LABEL}.json").write_text("{}")
    refused = _send(tmp_path)
    assert refused.returncode == 4 and not sent.exists()
    assert any(line.decode() in refused.stderr and "a stop is on record" in why for line, why in _REFUSALS.items())
    _send(tmp_path, accepted="1")
    assert "hello" in sent.read_text()  # one it was already owed
