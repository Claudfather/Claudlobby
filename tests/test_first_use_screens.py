"""Claude's first-use screens: a start that meets one says so at once, and what gets the bot past it.

Claude Code opens with the text style and then its security notes until a person has opened it once on the account, and
with a question about the folder, or the git repository it lies in, when it finds no entry that trusts it. It can also
ask whether instructions may bring in files from outside the folder. In a bot's window nobody presses the key they wait
for. The samples are what real windows showed, with a made-up folder.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby import first_use, git_update, native_session, update_operation, update_services
from claudlobby.first_use import FirstUse
from claudlobby.supervision_inventory import Adapter
from tests.conftest import constructed_env
from tests.fixtures.current_runtime import current_runtime as cold  # noqa: F401
from tests.test_bot_operations import _worker_cli
from tests.test_missing_token_waits import FENCE, _channel_bot
from tests.test_telegram_token_env_name import GOOD_NAME, LIB_COMMON
from tests.test_update_services import StartingBotNative, Store, added_intent, declarations, intent

SAMPLES = Path(__file__).parent / "fixtures/pane-states"


def test_rolling_restart_uses_the_published_team_on_both_passes(cold, tmp_path):
    root, installation, _, _ = cold
    manifest = root / "fleet.yaml"
    pending = "fleet:\n  name: example\n  bots: # pending\n    manager: {}\n"
    manifest.write_text(pending)
    (tmp_path / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True,
        "projects": {str(root / "runtime/bots" / name): {"hasTrustDialogAccepted": True}
                     for name in ("manager", "worker")}}))
    command = """
        . "$1"
        svc_is_registered() { return 0; }
        claudlobby_cli() { echo "$7" >> "$HOME/restarted"; }
        emit_failure_alert() { echo "$3" >> "$HOME/alerts"; }
        rr_main --all
    """
    def roll():
        return subprocess.run(["/bin/bash", "-c", command, "roll", LIB_COMMON.parent / "rolling-restart.sh"],
                              env=constructed_env(HOME=tmp_path, CLAUDLOBBY_ROOT=root, CLAUDLOBBY_CLI=installation.cli),
                              capture_output=True, text=True, timeout=30)

    level = root / "runtime/bots/worker/.env"
    level.write_text("export NOTE='${CLAUDE_CONFIG_DIR:=example}'\n# HOME=comment\n")
    run = roll()
    assert run.returncode == 0, run.stderr
    assert (tmp_path / "restarted").read_text().splitlines() == ["manager", "worker"]
    assert not (tmp_path / "alerts").exists() and manifest.read_text() == pending

    (tmp_path / "restarted").unlink()
    # Spelling out even the usual directory selects a different Claude state file.
    explicit = tmp_path / ".claude/.claude.json"
    explicit.parent.mkdir(exist_ok=True)
    explicit.write_text("{}")
    implicit = (tmp_path / ".claude.json").read_bytes()
    for key, override in [
        ("CLAUDE_CONFIG_DIR", f"export CLAUDE_CONFIG_DIR='{tmp_path}/.claude'\n"),
        ("CLAUDE_CONFIG_DIR", f"export TEAM_LABEL=ops CLAUDE_CONFIG_DIR='{tmp_path}/.claude'\n"),
        ("CLAUDE_CONFIG_DIR", 'export NOTE="${CLAUDE_CONFIG_DIR:=example}"\n'),
        ("HOME", f"export HOME='{tmp_path}/different'\n"),
    ]:
        level.write_text(override)
        run = roll()
        assert run.returncode == 1 and key in run.stderr and str(tmp_path) not in run.stderr
        assert (tmp_path / "alerts").read_text().splitlines() == [run.stderr.strip()]
        assert not (tmp_path / "restarted").exists() and level.read_text() == override
        assert explicit.read_text() == "{}" and (tmp_path / ".claude.json").read_bytes() == implicit
        (tmp_path / "alerts").unlink()
    level.unlink()

    # The same answers no longer cover the workspace once a repository encloses both bots.
    subprocess.run(["git", "init", "-q", root], env=constructed_env(), check=True)
    run = roll()
    assert run.returncode == 1 and "Git root" in run.stderr
    assert (tmp_path / "alerts").read_text().splitlines() == [run.stderr.strip()]
    assert not (tmp_path / "restarted").exists() and manifest.read_text() == pending


@pytest.mark.parametrize("marker", ["repository", "worktree"])
def test_restart_checks_the_selected_profile_and_enclosing_repository(tmp_path, monkeypatch, marker):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / ".claude"
    home.mkdir()
    root = tmp_path / "repo"
    source = root if marker == "repository" else tmp_path / "source"
    subprocess.run(["git", "init", "-q", source], env=constructed_env(), check=True)
    if marker == "worktree":
        subprocess.run(["git", "-C", source, "-c", "user.name=Example", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "initial"], env=constructed_env(), check=True)
        subprocess.run(["git", "-C", source, "worktree", "add", "--detach", root], env=constructed_env(), check=True)
    bot = root / "runtime/bots/worker"
    bot.mkdir(parents=True)
    state = {"hasCompletedOnboarding": True, "projects": {str(root): {"hasTrustDialogAccepted": True}}}
    (tmp_path / ".claude.json").write_text(json.dumps(state))
    implicit = "# CLAUDE_CONFIG_DIR=unused"
    explicit = f"CLAUDE_CONFIG_DIR='{home}'"
    assert first_use.restart_problem(bot, implicit, {}) is None
    assert first_use.restart_problem(bot, explicit, {})
    current = home / ".claude.json"
    current.write_text(json.dumps(state))
    assert first_use.restart_problem(bot, explicit, {}) is None
    legacy = home / ".config.json"
    for also, reason in [
        ("{}", "setup is incomplete"),
        (json.dumps(dict(state, projects={str(bot): {"hasTrustDialogAccepted": True}})), "Git root"),
        ('{"hasCompletedOnboarding":1}', "setup is incomplete"),
        ("broken-private-data", "Cannot verify"),
        ("[]", "Cannot verify"),
    ]:
        legacy.write_text(also)
        for conf in (implicit, explicit):
            problem = first_use.restart_problem(bot, conf, {})
            assert reason in problem and str(tmp_path) not in problem and "private-data" not in problem
            assert legacy.read_text() == also
    legacy.unlink()
    legacy.symlink_to(current)
    assert "Cannot verify" in first_use.restart_problem(bot, implicit, {})


@pytest.mark.parametrize("marker", ["directory", "file"])
def test_invalid_git_marker_cannot_lend_its_parents_trust(tmp_path, monkeypatch, marker):
    monkeypatch.setenv("HOME", str(tmp_path))
    bot = tmp_path / "worker"
    bot.mkdir()
    if marker == "directory":
        (tmp_path / ".git").mkdir()
    else:
        (tmp_path / ".git").write_text("gitdir: elsewhere\n")
    (tmp_path / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True, "projects": {str(tmp_path): {"hasTrustDialogAccepted": True}}}))
    assert "Cannot verify" in first_use.restart_problem(bot, "", {})


STYLE, NOTES, TRUST, OUTSIDE = ((SAMPLES / f"first-use-{name}.txt").read_text() for name in first_use.SCREENS)
REPOSITORY = (SAMPLES / "first-use-trust-repository.txt").read_text()
SCREENS = [("text-style", STYLE), ("security-notes", NOTES), ("trust-folder", TRUST),
           ("trust-folder", REPOSITORY), ("outside-files", OUTSIDE)]
RULE = "─" * 60
BOX = f"\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on\n"
TALK = "● Done.\n" + BOX

# What tmux answers: the window is the one in the file, once this many waits are over.
TMUX = """#!/bin/sh
echo "$*" >> "$HOME/tmux"
case "$*" in
*capture-pane*) [ "$(wc -l < "$HOME/naps")" -lt "$(cat "$HOME/drawn-after")" ] || cat "$HOME/window" ;;
*has-session*) [ ! -e "$HOME/gone" ] ;;
esac
"""
# Only a wait moves the clock, one second each, so a slow machine changes nothing.
CLOCK = ('sleep() { echo >> "$HOME/naps"; }; '
         'date() { if [ "$*" = +%s ]; then echo $(($(wc -l < "$HOME/naps"))); else command date "$@"; fi; }; ')
# The trap throws away what this prints, so it writes a file.
ERRORS = 'emit_script_error() { echo "$*" >> "$HOME/errors"; };'
SEEN = "FIRST_USE — its window waits"


@pytest.fixture
def bot(tmp_path):
    """A channel bot whose bridge never comes up, though its token is there."""
    bot, home = _channel_bot(tmp_path, GOOD_NAME), tmp_path / "home"
    with (bot / "bot.conf").open("a") as conf:
        conf.write(f'BOT_SERVICE=b1\nTMUX_TMPDIR="{tmp_path}"\n# CLAUDE_CONFIG_DIR="{home}/.claude"\n')
    (bot / "logs").mkdir()
    home.mkdir()
    (home / "naps").touch()
    (home / "drawn-after").write_text("0")
    (home / "tmux.sh").write_text(TMUX)
    (home / "tmux.sh").chmod(0o755)
    show(tmp_path, TALK)
    return bot


def show(tmp_path, window):
    (tmp_path / "home/window").write_text(window)


def shell(tmp_path, bot, script, *, file=LIB_COMMON, **env):
    home = tmp_path / "home"
    r = subprocess.run(["bash", "-c", f'. "$1"; {script}', "_", str(file), str(bot)], capture_output=True, text=True,
                       env=constructed_env(HOME=home, TMUX_BIN=home / "tmux.sh", **env), timeout=60)
    assert r.returncode == 0, r.stderr
    return r


def naps(tmp_path):
    return len((tmp_path / "home/naps").read_text())


def seen_by(tmp_path, bot, *windows):
    """What each window reads as, "" for none of the screens."""
    for i, window in enumerate(windows):
        (tmp_path / f"w{i}").write_text(window)
    r = shell(tmp_path, bot, f'for i in $(seq 0 {len(windows) - 1}); do '
              f'cat "{tmp_path}/w$i" > "$HOME/window"; window_first_use b1 worker || echo; done')
    from claudlobby.standalone.pane_state import first_use_screen
    assert r.stdout.splitlines() == [first_use_screen(window.splitlines()) or "" for window in windows]
    return r.stdout.splitlines()


def test_only_the_screens_themselves_are_taken_for_them(tmp_path, bot):
    assert seen_by(tmp_path, bot, STYLE, NOTES, NOTES.replace("notes:", "notes"), NOTES.rstrip("\n") + "\n\n\n") == [
        "text-style", "security-notes", "security-notes", "security-notes"]
    # The question has a rule above it, and in a narrow window its folder takes several lines.
    narrow = TRUST.replace(" /home/user/bots/worker", " │ /home/user/a-long-folder/\n │ bots/worker")
    assert seen_by(tmp_path, bot, TRUST, narrow, TRUST + "\n\n", REPOSITORY) == ["trust-folder"] * 4
    more = OUTSIDE.replace("    /home/user/notes.txt\n", "    /home/user/notes.txt\n" * 9)
    assert seen_by(tmp_path, bot, OUTSIDE, more, OUTSIDE + "\n\n") == ["outside-files"] * 3
    # Somebody talks about them, in a window that has its input box, or none of it on this page.
    others = [f"● It shows:\n\n{STYLE}{BOX}", f"● It shows:\n\n{NOTES}{BOX}", f"● It shows:\n\n{TRUST}{BOX}",
              f"● It shows:\n\n{REPOSITORY}{BOX}", TRUST.replace("Trust this folder?", "Trust this server?"),
              f"{STYLE}\n{RULE}\n Do you trust this folder?\n", f"● It asked:\n{TRUST}\n ✻ Reading… (3s)\n",
              "● It asks: Trust this folder?\n enter to confirm · esc to cancel\n",
              f"● It shows:\n\n{OUTSIDE}{BOX}", f"● It asked:\n{OUTSIDE}\n ✻ Reading… (3s)\n",
              "● It asks: Allow external CLAUDE.md file imports?\n enter to confirm · esc to disable\n",
              " Security notes:\n\n ● Read them, then\n Press Enter to continue\n ✻ Reading… (3s)\n",
              "● I would Choose the text style that looks best with your terminal\n To change this later, run /theme\n",
              # a panel of Claude's in place of its input box, as /model draws one
              f"● It shows:\n\n{STYLE}\n{'▔' * 80}\n  Select model\n  ❯ 1. Default\n",
              f"● It shows:\n\n{NOTES}\n{'▔' * 80}\n  Select model\n Press Enter to continue\n",
              f"● It shows:\n\n{TRUST}\n{'▔' * 80}\n  Select model\n enter to confirm · esc to cancel\n"]
    others += [path.read_text() for path in sorted(SAMPLES.glob("*.txt")) if not path.name.startswith("first-use")]
    assert seen_by(tmp_path, bot, *others) == [""] * len(others)


WAIT = CLOCK + 'wait_bridge_ready_state "$2" 7 "" x b1 b1 || echo " $?"'


@pytest.mark.parametrize("screen, window", SCREENS)
def test_a_start_ends_its_wait_as_soon_as_the_screen_is_drawn(tmp_path, bot, screen, window):
    show(tmp_path, window)
    (tmp_path / "home/drawn-after").write_text("2")
    assert shell(tmp_path, bot, WAIT).stdout == "first_use 1\n"
    assert naps(tmp_path) == 2


def test_a_start_keeps_its_wait_for_a_slow_bridge(tmp_path, bot):
    assert shell(tmp_path, bot, WAIT).stdout == "no_bridge 1\n"
    assert naps(tmp_path) == 7


def test_the_window_of_a_bot_that_is_ready_is_not_looked_at(tmp_path, bot):
    show(tmp_path, STYLE)
    (bot / "bot.conf").write_text("BOT_SERVICE=b1\n")
    assert shell(tmp_path, bot, WAIT).stdout == "no_handle"
    assert "capture-pane" not in (tmp_path / "home/tmux").read_text()


@pytest.mark.parametrize("folder, command", [("", "claude"), ("/a/b c", r"CLAUDE_CONFIG_DIR=/a/b\ c claude")])
@pytest.mark.parametrize("screen, window", SCREENS)
def test_the_start_up_log_says_what_to_do_and_records_no_script_error(tmp_path, bot, screen, window, folder,
                                                                         command):
    """start-bot.sh's own lines after its launch, and the start-up prompt, under its error trap: macOS's bash runs that
    inside a substitution too."""
    show(tmp_path, window)
    text = LIB_COMMON.with_name("start-bot.sh").read_text()
    start = text.index('if _bstate="$(')
    lines = text[start:text.index("\nesac\n", start) + 6]
    r = shell(tmp_path, bot, f"""set -euo pipefail; true
        {ERRORS} install_error_trap "$2"
        emit_fleet_event() {{ echo "$1 $3"; }}
        BOT_DIR=$2 BOT_ID=b1 _rc_timeout_s=9 _session_pid="" _pretoken=x TMUX_SESSION=b1 TMUX_SOCKET=b1
        LOG=$2/logs/startup.log _poll_start=$(date +%s)
        {lines}
        _startup_send "$BOT_DIR" b1 b1 "$LOG" 1 startup STARTUP "carry on"
        echo "rc $?" """, FLEET_NAME="acme", **({"CLAUDE_CONFIG_DIR": folder} if folder else {}))
    timeout, miss, end = r.stdout.splitlines()
    assert timeout.startswith("rc_timeout ") and json.loads(timeout.split(" ", 1)[1])["last_state"] == "first_use"
    assert miss == 'send_miss {"session":"b1","reason":"recipient-first-use"}' and end == "rc 0"
    start = "run claudlobby --fleet acme bot start b1"
    note = (f"{SEEN} at Claude's first-use screen ({first_use.SCREENS[screen]}), and does not get past it by itself: "
            + (f"{start}; if it asks again, open {command} once in {bot}, answer Yes, and run it again"
               if screen == "trust-folder" else
               f"open {command} once in {bot} {first_use.ANSWER}, then {start}" if screen == "outside-files" else
               f"open {command} once in a terminal on this computer, {first_use.DO}, then {start}"))
    log = [line.split(" ", 1)[1] for line in (bot / "logs/startup.log").read_text().splitlines()]
    assert log == [note, f"STARTUP — NOT SENT: {note}"]
    typed = (tmp_path / "home/tmux").read_text()
    assert "send-keys" not in typed and "paste-buffer" not in typed
    assert not (tmp_path / "home/errors").exists()


def test_a_window_at_no_such_screen_is_logged_as_before(tmp_path, bot):
    """The screen went away between the start's two looks, and a menu refuses the prompt."""
    text = LIB_COMMON.with_name("start-bot.sh").read_text()
    start = text.index('if [ "$_bstate" = "not_mine" ]')
    lines = text[start:text.index("\n        fi\n", start) + 12]
    menu = SAMPLES / "usage-limit-menu.txt"
    r = shell(tmp_path, bot, f"""set -euo pipefail; true
        {ERRORS} install_error_trap "$2"
        emit_fleet_event() {{ :; }}; ts_iso() {{ echo t; }}
        _bstate=first_use _elapsed=3 LOG=$2/logs/startup.log TMUX_SESSION=b1 TMUX_SOCKET=b1
        {lines}
        cp "{menu}" "$HOME/window"
        _startup_send "$2" b1 b1 "$LOG" 1 startup STARTUP "carry on" """)
    assert r.stdout == "" and not (tmp_path / "home/errors").exists()
    assert (bot / "logs/startup.log").read_text().splitlines() == [
        "t TIMEOUT — 3s elapsed (wall clock), last bridge_state=first_use, proceeding anyway",
        "t STARTUP — NOT SENT: the input box already held text, or a menu held the screen; no payload or Enter was sent"]


def start_unread(tmp_path, bot, *, at_wait=":", stand_in=""):
    """A new conversation with a saved handoff, in a window that gives no answer: start-bot.sh's own lines from its
    first prompt through its alert. Returns what they say, and the startup log."""
    text = LIB_COMMON.with_name("start-bot.sh").read_text()
    lines = text[text.index('\nfresh_session_resume "$_native_mode"'):text.index("\n# Verify the Telegram inbound bridge")]
    (tmp_path / "home/window").unlink()
    (tmp_path / "home/tmux").touch()
    (bot / ".claude").mkdir(exist_ok=True)
    (bot / ".claude/session.md").write_text("Half done.\n")
    r = shell(tmp_path, bot, f"""set -euo pipefail; true
        {ERRORS} install_error_trap "$2"
        sleep() {{ echo >> "$HOME/naps"; {at_wait}; }}; ts_iso() {{ echo t; }}
        emit_fleet_event() {{ echo "$1 $3"; }}; emit_failure_alert() {{ echo "alert $2: $3 | ${{*:4}}"; }}
        {stand_in}
        trap 'echo "ended $?"; exit 0' EXIT
        BOT_DIR=$2 BOT_ID=b1 BOT_NAME=b1 TMUX_SESSION=b1 TMUX_SOCKET=b1 LIB_DIR=$2/none LOG=$2/logs/startup.log
        _native_mode=fresh _native_session_id="" _PANE_READY_TICKS_BOOT=1
        SESSION_RESUME_COMMAND="read the handoff" STARTUP_PROMPT="carry on"
        {lines}
        echo "went on" """)
    assert "send-keys" not in (tmp_path / "home/tmux").read_text()
    return r.stdout.splitlines(), (bot / "logs/startup.log").read_text().splitlines()


MISS = 'send_miss {"session":"b1","reason":"recipient-unreadable"}'
RESUME = "t RESUME — injecting resume command [unverifiable; fresh session]: read the handoff"
UNREAD = "NOT SENT: the screen could not be read; nothing was typed"
AT = 'n=$(($(wc -l < "$HOME/naps")))'


def unread_alert(prompts):
    return (f"alert start_pane_unreadable: b1 was started, but its screen could not be read, so the start did not send "
            f"{prompts}. Nothing sends this again while it runs. Look at the bot's window; if it stands at an empty "
            "prompt, write to the bot. | b1")


@pytest.mark.parametrize("at_wait", [":", f'{AT}; [ $n != 2 ] || touch "$HOME/gone"; [ $n != 3 ] || rm "$HOME/gone"'],
                         ids=["the session is there", "the session is missed once"])
def test_a_start_whose_window_stays_unreadable_goes_on_and_says_so_once(tmp_path, bot, at_wait):
    """Nothing is typed blind. The first prompt waits ten looks, the second none, and one alert names both."""
    said, log = start_unread(tmp_path, bot, at_wait=at_wait)
    assert said == [MISS, MISS, unread_alert("its resume command or its startup prompt"), "went on", "ended 0"]
    assert log == [RESUME, f"t RESUME — {UNREAD}", f"t STARTUP — {UNREAD}"]
    # The start owns these ten waits. The two shorter rereads are inside
    # the Python sender, outside the shell clock (test_message_transport).
    assert naps(tmp_path) == 10
    assert not (tmp_path / "home/errors").exists()


def test_the_alert_names_only_the_prompt_that_was_not_sent(tmp_path, bot):
    said, log = start_unread(tmp_path, bot, stand_in="""pane_send_verified() {
            case "$3" in "set +H; "*) echo "sent $3"; return 0 ;; esac
            _PANE_SEND_WHY=recipient-unreadable; return 4; }""")
    assert said == ["sent set +H; carry on", unread_alert("its resume command"), "went on", "ended 0"]
    assert log == [RESUME, f"t RESUME — {UNREAD}"]


def test_a_start_whose_session_is_gone_ends(tmp_path, bot):
    (tmp_path / "home/gone").touch()
    said, log = start_unread(tmp_path, bot)
    assert said == [MISS, "ended 1"]
    assert log == [RESUME, "t RESUME — NOT SENT: the session is gone, so the start ends"]
    assert naps(tmp_path) == 2  # two consecutive misses end the startup wait


LOG_WAIT = CLOCK + f'wait_bridge_ready "$2" 7 {FENCE} || echo "$? $WAIT_BRIDGE_READY_OUTCOME"'


def logged(bot, *lines):
    (bot / "logs/startup.log").write_text("".join(f"t {line}\n" for line in (FENCE, *lines)))


@pytest.mark.parametrize("folder", ["", "/a/b c"])
def test_bot_start_ends_its_wait_with_the_screen_and_the_bots_own_account(tmp_path, bot, folder):
    logged(bot, SEEN)
    show(tmp_path, NOTES)
    if folder:
        with (bot / "bot.conf").open("a") as conf:
            conf.write(f'export CLAUDE_CONFIG_DIR="{folder}"\n')
    r = shell(tmp_path, bot, LOG_WAIT)
    assert (r.stdout, naps(tmp_path)) == (f"1 first-use\tsecurity-notes\t{folder}\n", 0)
    assert first_use.answered(r.stdout[2:]) == FirstUse("security-notes", folder)


def test_a_screen_logged_by_a_start_whose_window_has_moved_on_ends_no_wait(tmp_path, bot):
    logged(bot, SEEN)
    r = shell(tmp_path, bot, LOG_WAIT)
    assert (r.stdout, naps(tmp_path)) == ("1 \n", 3)
    logged(bot, SEEN, "BRIDGE_READY up")
    show(tmp_path, STYLE)
    assert shell(tmp_path, bot, LOG_WAIT + "; echo $WAIT_BRIDGE_READY_OUTCOME").stdout == "bridge\n"


def native(tmp_path, bot, script):
    return shell(tmp_path, bot, script, file=LIB_COMMON.with_name("supervisor.sh")).stdout


def test_the_native_readiness_check_names_the_screen(tmp_path, bot, monkeypatch):
    show(tmp_path, STYLE)
    check = f'svc_activation_bot_ready "{tmp_path}/root" "$2" 0 {FENCE} "{tmp_path}"'
    logged(bot, SEEN)
    assert native(tmp_path, bot, check) == "first-use\ttext-style\t\n"
    # A bot without a channel logs that it is ready at once: only its session's start is still waited for.
    cli = tmp_path / "home/cli"
    cli.write_text("#!/bin/sh\nexit 75\n")
    cli.chmod(0o755)
    (bot / "bot.conf").write_text(f'BOT_SERVICE=b1\nTMUX_TMPDIR="{tmp_path}"\nCLAUDLOBBY_CLI="{cli}"\n')
    logged(bot, "READY — non-channel bot, no poller to await")
    assert native(tmp_path, bot, check) == "first-use\ttext-style\t\n"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMUX_BIN", str(tmp_path / "home/tmux.sh"))
    launched(bot, tmp_path)
    assert first_use.waiting(Adapter(), bot) == FirstUse("text-style")
    assert f"-L b1 capture-pane -t ={bot.name}: -p" in (tmp_path / "home/tmux").read_text()
    show(tmp_path, TALK)
    assert first_use.waiting(Adapter(), bot) is None
    assert native(tmp_path, bot, check + "; echo $?").strip().isdigit()


# -- what the commands make of it ----------------------------------------------


@pytest.mark.parametrize("line, seen", [
    ("first-use\ttext-style\t\n", FirstUse("text-style")),
    ("first-use\tsecurity-notes\t/a/b c", FirstUse("security-notes", "/a/b c")),
    ("first-use\tanother\t", None), ("first-use", None), ("bridge-ready", None), ("no-token", None), ("", None)])
def test_an_answer_names_a_known_screen_or_none(line, seen):
    assert first_use.answered(line) == seen


def test_a_person_opens_claude_on_the_bots_own_account():
    assert FirstUse("text-style").command == "claude"
    assert FirstUse("text-style", "/a/b c").command == "CLAUDE_CONFIG_DIR='/a/b c' claude"


def test_the_command_to_run_then_names_the_team():
    way_on = f"open claude once in a terminal on this computer, {first_use.DO}; then run claudlobby "
    assert FirstUse("text-style").way_on("ada", "acme", Path("/b")) == way_on + "--fleet acme bot start ada"
    assert FirstUse("text-style").way_on("ada", None, Path("/b")) == way_on + "bot start ada"


def test_the_question_about_the_folder_takes_a_new_start_first():
    """A start enters the folder as trusted. Where that is not enough, a person answers once, in that very folder."""
    seen = FirstUse("trust-folder", "/a/b c")
    assert str(seen) == "waits at Claude's first-use screen (the question whether to trust the folder)"
    assert seen.way_on("ada", "acme", Path("/bots/a da")) == (
        "run claudlobby --fleet acme bot start ada; if it asks again, open CLAUDE_CONFIG_DIR='/a/b c' claude once in "
        "'/bots/a da', answer Yes, and run it again")


def test_the_question_about_files_outside_is_a_persons_to_answer():
    seen = FirstUse("outside-files", "/a/b c")
    assert str(seen) == "waits at Claude's first-use screen (the question about files outside the bot's folder)"
    assert seen.way_on("ada", "acme", Path("/bots/a da")) == (
        "open CLAUDE_CONFIG_DIR='/a/b c' claude once in '/bots/a da' and answer the question: No keeps those files out, "
        "Yes lets the bot read them; then run claudlobby --fleet acme bot start ada")


def test_the_updaters_words_are_the_same():
    """git_update.py runs on its own too, so it holds them itself."""
    for name in first_use.SCREENS:
        way_on = ("host update continue tries again; if that ends there too, claude says what to do"
                  if name == "trust-folder" else "claude says how to answer it" if name == "outside-files" else
                  f"Open claude once in a terminal on this computer, {first_use.DO}")
        assert git_update._WHY_DOWN[name][0].format("claude") == f"its window {FirstUse(name)}. {way_on}"


def launched(bot_dir, tmp_path):
    """A launch whose session has not reported its start."""
    (bot_dir / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "account").mkdir(exist_ok=True)
    if not (bot_dir / "bot.conf").exists():
        (bot_dir / "bot.conf").write_text("BOT_SERVICE=b1\n")
    native_session.launch(bot_dir, "b1", tmp_path, tmp_path / "account")


def test_only_a_launch_whose_session_has_not_reported_its_start_is_looked_at(tmp_path):
    calls = []
    adapter = SimpleNamespace(session_screen=lambda *args: calls.append(args) or STYLE)
    bot_dir = tmp_path / "b1"
    bot_dir.mkdir()
    assert first_use.waiting(adapter, bot_dir) is None and calls == []
    launched(bot_dir, tmp_path)
    assert first_use.waiting(adapter, bot_dir) == FirstUse("text-style")
    assert calls == [(bot_dir, "b1", str(tmp_path))]
    receipt = bot_dir / "data" / native_session.NAME
    def reported(*args):
        calls.append(args)
        receipt.write_text(receipt.read_text().replace('"pending": true', '"pending": false'))
        return STYLE

    adapter.session_screen = reported
    assert first_use.waiting(adapter, bot_dir) is None and len(calls) == 2
    assert first_use.waiting(adapter, bot_dir) is None and len(calls) == 2


@pytest.mark.parametrize("answer", [None, OSError("no")])
def test_nobody_can_tell_is_no_screen(tmp_path, answer):
    def capture(*_args):
        if isinstance(answer, OSError):
            raise answer
        return answer
    (tmp_path / "b1").mkdir()
    launched(tmp_path / "b1", tmp_path)
    assert first_use.waiting(SimpleNamespace(session_screen=capture), tmp_path / "b1") is None


@pytest.mark.parametrize("action", ["start", "restart"])
def test_the_person_is_told_which_screen_and_what_to_do(cold, monkeypatch, capsys, action):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    if action == "start":
        worker.host.states[worker.native.target] = "enabled loaded inactive"
    worker.native.readiness = "first-use\tsecurity-notes\t/a/b c"
    failed = worker.call("bot", action, "worker", expected=6)
    assert failed["error"]["code"] == "unavailable"
    assert failed["error"]["message"] == ("worker waits at Claude's first-use screen (the security notes), and does not "
                                          "get past it by itself")
    assert failed["error"]["hint"] == ("open CLAUDE_CONFIG_DIR='/a/b c' claude once in a terminal on this computer, keep "
                                       "the text style and press Enter past the security notes; then run claudlobby bot "
                                       "start worker")
    worker.native.readiness = "first-use\ttrust-folder\t"
    assert worker.call("bot", "restart", "worker", expected=6)["error"]["hint"] == (
        "run claudlobby bot start worker; if it asks again, open claude once in "
        f"{worker.root}/runtime/bots/worker, answer Yes, and run it again")
    assert failed["data"]["native_outcome"] == "unknown" and failed["data"]["target"] == worker.native.target


@pytest.mark.parametrize("session", ["ready", "unknown"])
def test_bot_start_replaces_a_bot_that_waits_there(cold, monkeypatch, capsys, session):  # noqa: F811
    """A person has opened Claude since, which that bot's process never learns. One that shows none of the screens is
    treated as before: its session is on its way, or nobody can tell."""
    worker = _worker_cli(cold, monkeypatch, capsys)
    bot_dir, window = worker.root / "runtime/bots/worker", [STYLE]
    monkeypatch.setattr(worker.native, "session_screen", lambda *_: window[0], raising=False)
    worker.native.session = session

    def wait_there():
        native_session.launch(bot_dir, "com.example.worker", worker.private_tmpdir, worker.account)
    wait_there()
    started = worker.call("bot", "start", "worker")["data"]
    assert (started["changed"], started["readiness"], worker.native.actions) == (True, "bridge_ready", ["start"])
    wait_there()
    window[0] = ""
    if session == "ready":
        assert worker.call("bot", "start", "worker")["data"]["changed"] is False
    else:
        assert worker.call("bot", "start", "worker", expected=6)["error"]["code"] == "unavailable"
    assert worker.native.actions == ["start"]


@pytest.mark.parametrize("added, been_past, fails", [
    (False, False, None), (False, True, None), (True, False, None), (True, True, None),
    (False, True, "svc_activation_bot_fence"), (True, True, "svc_bot_enroll_exact")])
def test_continue_starts_the_bot_again_that_an_update_left_there(tmp_path, monkeypatch, added, been_past, fails):
    """Once for each run, and only while its window still waits there. The first start's log lines answer nothing for
    the second, though the old window is still up when its start returns. A start that `fails` is made again by the next
    run, and until then the bot is still said to wait at the screen."""
    row = added_intent(tmp_path, monkeypatch)[0] if added else intent(tmp_path)
    row.update(bot_binding=[str(tmp_path), "b1", str(tmp_path)], disposition="running")
    if added:
        monkeypatch.setattr(update_services, "observe_added_absence", lambda *_: {"absent": True})
    else:
        row["saved_native"] = row["restore_native"] = "enabled loaded active"
        declarations(monkeypatch, row)
    key, store = row["target"], Store(tmp_path, row)
    store.record.update(phase="done", job_dispatch={"state": "entered", "attempt": 1})
    account = tmp_path / "account"
    (tmp_path / "bot.conf").write_text(f"BOT_SERVICE=b1\nCLAUDE_CONFIG_DIR='{account}'\n")
    launched(tmp_path, tmp_path)
    screen = f"first-use\ttext-style\t{account}"
    shown, starts, logged = [screen], [screen], set()  # the window, what the starts to come will show, fences with lines
    failing = [None]

    class Waiting(StartingBotNative):
        def session_screen(self, *args):
            return STYLE if shown[0] else TALK

        def call(self, function, *args, timeout=30):
            if function == failing[0]:
                failing[0] = None
                return subprocess.CompletedProcess([], 4, "", "not now")
            if function == "svc_activation_bot_ready":
                fence = args[3]
                if fence not in logged and starts:
                    shown[0] = starts.pop()
                    logged.add(fence)
                if shown[0]:
                    return subprocess.CompletedProcess([], 0, shown[0], "")
            if function == "svc_activation_bot_fence" and logged:
                return subprocess.CompletedProcess([], 0, f"210\tRR_FENCE_{len(logged)}", "")
            if function in {"svc_activation_start", "svc_activation_resume"}:
                self.state = "enabled loaded active"
            if function == "svc_bot_enroll_exact":
                self.calls.append((function, args))
                starts.append("" if been_past else screen)
                return subprocess.CompletedProcess([], 0, "", "")
            return super().call(function, *args, timeout=timeout)

    adapter = Waiting(store, key)
    snapshot = {"data_root": str(tmp_path)}
    restarts = lambda: [args for name, args in adapter.calls if name == "svc_bot_enroll_exact"]  # noqa: E731

    def one_run():
        update_operation._restore_one(store, key, adapter, snapshot, store.load()["consumers"][key])
        return store.record["consumers"][key]
    kept = one_run()
    assert kept["restore_error"] == ("bot waits at Claude's first-use screen (the text style); "
                                     "its original start remains pending")
    assert (kept["restore"], kept["no_token"], kept["first_use"]) == (
        "pending", False, {"screen": "text-style", "own_account": True})
    assert str(account) not in json.dumps(kept) and restarts() == []
    if fails:
        failing[0] = fails
        kept = one_run()
        assert (kept["restore"], kept["first_use"]) == ("pending", {"screen": "text-style", "own_account": True})
        assert kept["restore_error"] == ("bot waits at Claude's first-use screen (the text style); starting it again "
                                         f"failed: {fails} {key}: native refusal (4)")
    kept = one_run()
    source, installed = row["declaration"]["source"], row.get("destination") or str(tmp_path / "example.service")
    assert [tuple(map(str, args)) for args in restarts()] == [(source, installed, key, str(tmp_path), "update")]
    if been_past:
        assert kept["restore"] == "done" and not {"first_use", "restore_error"} & set(kept)
    else:
        assert kept["restore"] == "pending" and kept["first_use"]["screen"] == "text-style"
        shown[0] = ""  # it moved on by itself: somebody pressed Enter in the bot's own window
        assert one_run()["restore"] == "done" and len(restarts()) == 1


@pytest.mark.parametrize("own_account, claude", [(False, "claude"), (True, (
    "claude on the account the bot uses (claudlobby --fleet acme bot status BOT shows the command)"))])
def test_the_update_says_which_screen_and_what_to_do(own_account, claude):
    from tests.test_update_failed_unit import RETRY, bot, finished
    seen = {"screen": "security-notes", "own_account": own_account}
    record = finished(bot("ada", first_use=seen), bot("bea", first_use=seen))
    said = (f"ada and bea (team acme) could not start: their windows wait at Claude's first-use screen (the security "
            f"notes). Open {claude} once in a terminal on this computer, {first_use.DO}.")
    assert git_update.failed_words(record) == [said]
    asked = finished(bot("ada", first_use={"screen": "trust-folder", "own_account": own_account}))
    assert git_update.failed_words(asked) == [
        "ada (team acme) could not start: its window waits at Claude's first-use screen (the question whether to trust "
        "the folder). host update continue tries again; if that ends there too, claudlobby --fleet acme bot status BOT "
        "says what to do."]
    asked = finished(bot("ada", first_use={"screen": "outside-files", "own_account": own_account}))
    assert git_update.failed_words(asked) == [
        "ada (team acme) could not start: its window waits at Claude's first-use screen (the question about files outside "
        "the bot's folder). claudlobby --fleet acme bot status BOT says how to answer it."]
    assert git_update.unhealthy_words(record).startswith(said) and git_update.unhealthy_words(record).endswith(RETRY)
