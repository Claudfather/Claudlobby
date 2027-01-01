"""A no that the caller takes is not recorded as an error, on bash 3.2 either (#1707).

`install_error_trap` records a script_error for a command that fails. A caller that takes a no, with
`||`, `if` or `&&`, is no failure, and bash 5 stays silent there. Bash 3.2, /bin/bash on macOS, runs
the trap inside `$( )` before the caller can take the no. So each case asks as the scripts ask, under
/bin/bash, and holds what the caller reads, the exit code, and that nothing was recorded. On Linux
/bin/bash is newer and the last of the three always holds: there the cases pin the first two.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.conftest import _write_exec, constructed_env, git_isolation_env

SCRIPTS = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts"
BASH = "/bin/bash"
BOOT = 1790000000

# A pane whose input box takes the typed text and keeps it. $SCREEN says when somebody scrolls in it, or
# that the session has ended.
TMUX = r"""#!/bin/sh
[ "$SCREEN" != ended ] || exit 1
at() { [ -e "$MARKS/$1" ]; }
case "$3 $*" in
    list-sessions*) echo "no server running on $TMUX_TMPDIR/tmux-$(id -u)/$2" >&2; exit 1 ;;
    *' -X cancel') : > "$MARKS/cancelled" ;;
    send-keys*' Enter') : > "$MARKS/entered" ;;
    send-keys*) : > "$MARKS/typed" ;;
    capture-pane*) at typed && text=hello || text=; printf 'a line\n\n──────────\n❯ %s\n──────────\n' "$text" ;;
    list-panes*) [ "$SCREEN" = open ] && echo 4242 ;;
    display-message*session_attached*)
        case "$SCREEN" in
            gone) exit 1 ;;
            nobody) echo '1 0' ;;
            open) echo '0 0' ;;
            *) at "$SCREEN" && echo '1 1' || echo '0 0' ;;
        esac ;;
    display-message*) exit 1 ;;
esac
"""

# The poller runs. Its environment can be read, unless $SCREEN is blind, and its parent has gone.
PS = r"""#!/bin/sh
case "$SCREEN $*" in
    *comm=,ppid=*) [ "$SCREEN" != gone ] && echo 'bun 4243 bun server.ts' ;;
    'blind eww'*) exit 1 ;;
    *eww*) echo "4242 bun server.ts TELEGRAM_STATE_DIR=$HOME/telegram" ;;
    *) exit 1 ;;
esac
"""

CLAUDRON = """#!/bin/sh
case "$*" in *--check*) exit 2 ;; esac
printf '%s' '{"ok": false, "error": "a rebase is stopped part-way"}'; exit 1
"""


class Host:
    """A made-up install. The scripts are links to the real ones; only where an error goes is replaced."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.fired, self.lib, self.bin = tmp_path / "fired", tmp_path / "lib", tmp_path / "bin"
        self.bot = self.root / "local/team/runtime/bots/worker"
        self.plain, self.repo = tmp_path / "plain", tmp_path / "repo"
        for folder in (self.lib, self.bin, self.plain, self.bot / "data", self.bot / "logs",
                       tmp_path / "marks", tmp_path / "me/telegram", tmp_path / "me/.claude"):
            folder.mkdir(parents=True)
        for script in SCRIPTS.iterdir():
            (self.lib / script.name).symlink_to(script)
        (self.lib / "lib-common.sh").unlink()
        (self.lib / "lib-common.sh").write_text(
            f'. "{SCRIPTS}/lib-common.sh"\nemit_script_error() {{ printf "%s: %s\\n" "$2" "$4" >> "$FIRED"; }}\n')
        for name, text in {"tmux": TMUX, "ps": PS, "claudron": CLAUDRON,
                           "uptime": '#!/bin/sh\n[ -n "$UP_SINCE" ] && echo "$UP_SINCE"\n',
                           "sysctl": f"#!/bin/sh\necho '{{ sec = {BOOT}, usec = 5 }} Mon'\n"}.items():
            _write_exec(self.bin / name, text)
        (self.bot / "bot.conf").write_text(
            f'TELEGRAM_BOT_HANDLE="made_up"\nTELEGRAM_STATE_DIR="{tmp_path}/me/telegram"\n'
            f'TMUX_SOCKET="made-up"\nexport CLAUDRON_VAULT_PATH="{self.plain}"\n')
        (tmp_path / "me/telegram/.env").write_text("TELEGRAM_BOT_TOKEN=made-up\n")
        (tmp_path / "me/telegram/bot.pid").write_text("4242\n")
        (tmp_path / "me/.claude/mcp-needs-auth-cache.json").write_text("not json")
        (self.bot / "logs/a.log").write_text("one line\n")
        self.env = git_isolation_env("/dev/null", base=constructed_env(
            PATH=f"{self.bin}:{os.environ['PATH']}", HOME=tmp_path / "me", TMPDIR=tmp_path,
            CLAUDLOBBY_ROOT=self.root, FLEET_NAME="team", FIRED=self.fired, MARKS=tmp_path / "marks",
            SCREEN="gone", BOT=self.bot, REPO=self.repo, PLAIN=self.plain, LIB=self.lib,
            PANE_SEND_SETTLE_S=0, PANE_SEND_VERIFY_TICKS=1))
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def run(self, *command, **env):
        done = subprocess.run([BASH, *map(str, command)], capture_output=True, text=True, timeout=60,
                              env={**self.env, **{key: str(value) for key, value in env.items()}})
        errors = self.fired.read_text().splitlines() if self.fired.exists() else []
        return done, errors

    def ask(self, question, **env):
        """What `question` leaves in $said and $rc, asked with the trap set, and the errors recorded."""
        done, errors = self.run("-c", 'set -euo pipefail; . "$LIB/lib-common.sh"; . "$LIB/supervisor.sh"\n'
                                f'install_error_trap ""; said= rc=0\n{question}\n'
                                'printf "%s|%s" "$said" "$rc"', **env)
        assert done.returncode == 0, done.stderr
        return done.stdout, errors

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.com", *map(str, args)],
                       env=self.env, check=True, capture_output=True, timeout=30)


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def _function(script, name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", (SCRIPTS / script).read_text(), re.S | re.M).group()


def test_an_error_nobody_takes_is_recorded(host):
    """The trap is set in these runs, so a silent case below says something."""
    said, errors = host.ask('fails() { said="$(false)"; rc=$?; }; set +e; fails')
    assert said == "|1" and errors


@pytest.mark.parametrize("since", ["", "2026-01-02 03:04:05"], ids=["uptime cannot say", "date cannot read it"])
def test_the_boot_time_comes_from_the_next_source(host, since):
    _write_exec(host.bin / "date", '#!/bin/sh\ncase "$1" in -d) exit 1 ;; esac\nexec /bin/date "$@"\n')
    assert host.ask('said="$(resolve_boot_epoch 2>/dev/null || true)"', UP_SINCE=since) == (f"{BOOT}|0", [])


@pytest.mark.parametrize("poller, state", [("gone", "no_bridge"), ("blind", "unknown"), ("orphan", "no_bridge")])
def test_the_bridge_of_a_poller_that_is_not_there(host, poller, state):
    question = '_OS=Darwin; said="$(bridge_state "$BOT" 2>/dev/null || true)"'
    assert host.ask(question, SCREEN=poller) == (f"{state}|0", [])


def test_an_auth_cache_that_cannot_be_read_is_said(host):
    said, errors = host.ask('said="$(mcp_auth_cache_note "$BOT" 2>/dev/null || true)"')
    assert said.startswith("AUTH_CACHE_UNKNOWN ") and said.endswith("|0") and errors == []


@pytest.mark.parametrize("scrolls_from, code, words", [
    (".", 4, "no payload or Enter was sent"),
    ("typed", 3, "payload typed, Enter not pressed"),
    ("entered", 3, "payload typed, Enter not pressed"),
])
def test_a_send_to_a_pane_in_which_somebody_scrolls(host, scrolls_from, code, words):
    question = 'pane_send_verified made-up worker hello 2>"$MARKS/said" || rc=$?; said=$(cat "$MARKS/said")'
    assert host.ask(question, SCREEN=scrolls_from) == (f"pane_send: recipient-copy-mode; {words}|{code}", [])


@pytest.mark.parametrize("screen, reason", [("gone", "recipient-unreadable"), ("nobody", "recipient-mode-not-left")])
def test_a_pane_whose_mode_cannot_be_read(host, screen, reason):
    question = 'pane_send_verified made-up worker hello 2>"$MARKS/said" || rc=$?; said=$(cat "$MARKS/said")'
    assert host.ask(question, SCREEN=screen) == (f"pane_send: {reason}; no payload or Enter was sent|4", [])


@pytest.mark.parametrize("box, code", [("a line", 1), ('────\n❯ Try "fix the tests"\n────', 0)],
                         ids=["no box", "a suggestion"])
def test_a_screen_that_is_not_ready_for_a_command(host, box, code):
    assert host.ask('if pane_at_rest "$BOX"; then :; else rc=1; fi', BOX=box) == (f"|{code}", [])


@pytest.mark.parametrize("screen", ["gone", "open"], ids=["no session", "no command"])
def test_a_turn_that_waits_on_nothing(host, screen):
    (host.bot / "data/.turn-open").touch()
    asked = [line.strip() for line in (SCRIPTS / "fleet-pulse.sh").read_text().splitlines()
             if re.search(r"\b_turn_waits_on\)", line)]
    assert len(asked) == 1 and asked[0].startswith("if ") and asked[0].endswith("; then")
    question = (_function("fleet-pulse.sh", "_turn_waits_on")
                + '_current_bot_dir=$BOT _bot_socket=made-up session_name=worker gap=600 _wait_name=\n'
                + f"{asked[0]} :; else rc=1; fi; said=$_wait_name")
    assert host.ask(question, SCREEN=screen) == ("|1", [])


@pytest.mark.parametrize("ended, code", [(False, 1), (True, 0)], ids=["no turn yet", "one has ended"])
def test_a_turn_since_the_compaction(host, ended, code):
    if ended:
        (host.bot / "data/.turn-ended").touch()
    question = _function("keepalive.sh", "_compact_turn_since") + "BOT_DIR=$BOT\nif ! _compact_turn_since 5; then rc=1; fi"
    assert host.ask(question) == (f"|{code}", [])


@pytest.mark.parametrize("question, answer", [
    ("pane_capture made-up worker || rc=$?", "|1"),
    ("window_first_use made-up worker || rc=$?", "|1"),
    ('bot_is_busy made-up worker "$BOT" || rc=$?', "|1"),
    ('PANE_READY_TICKS=1; pane_await_input_box made-up worker > "$MARKS/said" || rc=$?; said=$(cat "$MARKS/said")',
     "unverified|0"),
], ids=["the pane", "a first screen", "busy", "the input box"])
def test_a_look_at_a_session_that_has_ended(host, question, answer):
    assert host.ask(question, SCREEN="ended") == (answer, [])


@pytest.mark.parametrize("function, answer", [
    ("repo_remote_org", ""), ("repo_default_branch", "main"), ("repo_pull_blocker", "detached HEAD"),
])
def test_a_checkout_without_remote_or_branch(host, function, answer):
    host.git("init", "-q", host.repo)
    host.git("-C", host.repo, "commit", "-q", "--allow-empty", "-m", "a")
    host.git("-C", host.repo, "checkout", "-q", "--detach")
    assert host.ask(f'said=$({function} "$REPO") || rc=$?') == (f"{answer}|0", [])


def test_a_checkout_that_cannot_be_pulled(host):
    repo = host.plain / "repo"
    host.git("init", "-q", "-b", "main", repo)
    host.git("-C", repo, "commit", "-q", "--allow-empty", "-m", "a")
    host.git("-C", repo, "remote", "add", "origin", host.repo)
    host.git("-C", repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    done, errors = host.run(host.lib / "git-pull-all.sh", host.plain, "--status-nul")
    assert (done.stdout, done.returncode) == ("git-pull-all-v1\0repo\0failed\0", 1), done.stderr
    assert errors == []


def test_an_installed_project_outside_git_is_passed_over(host):
    for repo in (host.root, host.repo):
        host.git("init", "-q", repo)
        host.git("-C", repo, "remote", "add", "origin", "https://example.com/Org/repo.git")
    question = ('_editable_project_locations() { printf "%s\\n" "$PLAIN" "$REPO"; }\n'
                'while IFS= read -r one; do said="$said${one##*/} "; done < <(discover_framework_checkouts)')
    assert host.ask(question) == ("root repo |0", [])


def test_a_private_server_that_is_not_running(host):
    question = 'svc_activation_stop_private_server "$BOT" made-up "$TMPDIR" "$ABSENT" || rc=$?'
    assert host.ask(question, ABSENT="retired") == ("|0", [])
    assert host.ask(question, ABSENT="refuse") == ("|3", [])


def test_a_search_of_the_logs_without_a_hit(host):
    done, errors = host.run(host.lib / "tail-fleet.sh", "--grep", "nothing-like-it")
    assert (done.stdout, done.returncode) == ("tail-fleet: no log lines matching 'nothing-like-it'\n", 0), done.stderr
    assert errors == []


def test_a_vault_sync_that_is_refused(host):
    done, errors = host.run(host.lib / "vault-sync.sh")
    log = (host.root / "state/vault-sync.log").read_text()
    assert done.returncode == 0, done.stderr
    assert "engine has no 'sync --check' -- state unknown" in log and "claudron sync failed (rc=1)" in log
    assert errors == []
