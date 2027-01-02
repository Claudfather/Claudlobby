"""TELEGRAM_TOKEN_ENV_NAME is read only when it is a variable name.

bot.conf names the variable that holds a bot's Telegram token
(``TELEGRAM_TOKEN_ENV_NAME``), and three reads look the token up through that
name: start-bot.sh's own (bash ``${!name}``), the session shell's (in the
block start-bot.sh appends to the bot's ``.tmux-env``, which zsh sources on
macOS and bash on Linux), and ``resolve_bot_telegram_token`` in lib-common.sh,
which ``bridge_state`` calls. Each runs one
``case`` first. A value that holds anything but ASCII letters, digits and
underscores, or starts with a digit, reads no token, as an unset name does, and
logs one line that does not repeat it: a token written in place of a name is
not a variable name either, and the line must not print it. The hourly key
check (``key_checks``) reads the name from the loaded fleet, whose loader
refuses such a name outright (#2972), so none of these names can reach it.

The names here are plain values with no shell syntax in them: a hyphen, a
space, a leading digit, and the fake token itself.
"""

from __future__ import annotations

import fnmatch
import re
import shutil
import string
import subprocess
from pathlib import Path

import pytest

from claudlobby.known_values import SHELL_IDENT_RE
from tests.conftest import constructed_env

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "claudlobby" / "_runtime_scripts"
START_BOT = SCRIPTS / "start-bot.sh"
LIB_COMMON = SCRIPTS / "lib-common.sh"

#: The repository's fake Telegram token, never a real one.
TOKEN = "8888888:AAAAAAAAAAAAAAAAAAAA"
#: A token a .env tier exported itself, which a bad name must leave as it is.
TIER_TOKEN = "7777777:BBBBBBBBBBBBBBBBBBBB"
GOOD_NAME = "MY_TOKEN"
BAD_NAMES = {
    "hyphen": "MY-TOKEN",
    "space": "MY TOKEN",
    "leading-digit": "1TOKEN",
    "the-token-itself": TOKEN,
}
BAD = pytest.mark.parametrize("name", list(BAD_NAMES.values()), ids=list(BAD_NAMES))

#: The case all three reads run, as written in each.
CASE_PATTERN = "[0123456789]*|*[!ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_]*)"
NOTICE = "TELEGRAM_TOKEN_ENV_NAME is not a variable name"

#: start-bot.sh's own read: from the comment that opens it through the unset
#: that ends it. Both lines are older than the check, so a run of these tests on
#: a tree without it reads that tree's own read.
START_BOT_READ = (
    "# Resolve the Telegram token from the env-var name declared in fleet.yaml.",
    '[ -z "${TELEGRAM_BOT_TOKEN:-}" ] && unset TELEGRAM_BOT_TOKEN',
)
#: What start-bot.sh writes into the env file for the session shell's read, from
#: the comment that opens it through the heredoc's end.
SESSION_READ = ("# Resolve the Telegram token via the indirection var set in bot.conf. .env tiers", "TGTOKEOF")


def _block(first: str, last: str) -> str:
    """start-bot.sh from the line FIRST through the next line LAST, as written."""
    lines = START_BOT.read_text().splitlines()
    start = lines.index(first)
    return "\n".join(lines[start : lines.index(last, start) + 1]) + "\n"


def _token(stdout: str) -> str | None:
    """The TELEGRAM_BOT_TOKEN a run printed last, or None when it was unset."""
    value = [line for line in stdout.splitlines() if line.startswith("token=")][-1][len("token=") :]
    return None if value == "<unset>" else value


def _notices(text: str) -> list[str]:
    return [line for line in text.splitlines() if NOTICE in line]


def _env(name: str | None, tier_token: str | None = None, **extra) -> dict[str, str]:
    values = {GOOD_NAME: TOKEN, **extra}
    if name is not None:
        values["TELEGRAM_TOKEN_ENV_NAME"] = name
    if tier_token is not None:
        values["TELEGRAM_BOT_TOKEN"] = tier_token
    return constructed_env(**values)


# --- start-bot.sh's own read -------------------------------------------------


def _start_bot_read(tmp_path: Path, name: str | None, tier_token: str | None = None):
    """Run start-bot.sh's own read as start-bot.sh runs it: under
    `set -euo pipefail`, after lib-common.sh. Returns (rc, token, stderr, the
    lines it left in the bot's startup.log)."""
    bot = tmp_path / "bot"
    log = bot / "logs" / "startup.log"
    log.unlink(missing_ok=True)
    bot.mkdir(exist_ok=True)
    script = (
        'set -euo pipefail\n. "$1"\nBOT_DIR="$2"\n'
        + _block(*START_BOT_READ)
        + 'printf "token=%s\\n" "${TELEGRAM_BOT_TOKEN-<unset>}"\n'
    )
    r = subprocess.run(
        ["bash", "-c", script, "_", str(LIB_COMMON), str(bot)],
        env=_env(name, tier_token),
        capture_output=True,
        text=True,
        timeout=60,
    )
    token = _token(r.stdout) if r.returncode == 0 else None
    return r.returncode, token, r.stderr, log.read_text().splitlines() if log.exists() else []


@BAD
def test_start_bot_reads_no_token_through_a_name_that_is_not_a_variable_name(tmp_path, name):
    rc, token, err, log = _start_bot_read(tmp_path, name)
    assert rc == 0, f"start-bot.sh's read stopped the script: {err}"
    assert token is None
    assert name not in err
    assert len(log) == 1 and NOTICE in log[0] and "start-bot.sh" in log[0], log
    assert name not in log[0]
    # As an unset name does: no token of its own, and a tier's own token kept.
    assert _start_bot_read(tmp_path, None)[:2] == (0, None)
    assert _start_bot_read(tmp_path, name, TIER_TOKEN)[:2] == (0, TIER_TOKEN)
    assert _start_bot_read(tmp_path, None, TIER_TOKEN)[:2] == (0, TIER_TOKEN)


def test_start_bot_still_reads_a_variable_name(tmp_path):
    rc, token, err, log = _start_bot_read(tmp_path, GOOD_NAME)
    assert (rc, token, log) == (0, TOKEN, [])
    assert NOTICE not in err


# --- the session shell's read ------------------------------------------------


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_the_session_shell_reads_no_token_through_a_name_that_is_not_a_variable_name(tmp_path, shell):
    """The block start-bot.sh appends to the env file, written by start-bot.sh's
    own lines and sourced in each shell a session runs: bash on Linux, zsh on
    macOS."""
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed here; the session shell on macOS is zsh, and the macOS lane runs this")
    bot = tmp_path / "bot"
    env_file = tmp_path / "tmux-env"
    env_file.write_text("")
    written = subprocess.run(
        ["bash", "-c", '. "$1"\n' + _block(*SESSION_READ), "_", str(LIB_COMMON)],
        env=constructed_env(BOT_DIR=bot, BOT_ENV_FILE=env_file),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert written.returncode == 0, written.stderr
    log = bot / "logs" / "startup.log"

    def source(name, tier_token=None):
        log.unlink(missing_ok=True)
        r = subprocess.run(
            [shell, "-c", '. "$1"; printf "token=%s\\n" "${TELEGRAM_BOT_TOKEN-<unset>}"', "_", str(env_file)],
            env=_env(name, tier_token),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, (name, r.stderr)
        return _token(r.stdout), r.stderr, log.read_text().splitlines() if log.exists() else []

    for case, name in BAD_NAMES.items():
        token, err, lines = source(name)
        assert token is None, case
        assert name not in err, case
        assert len(lines) == 1 and NOTICE in lines[0] and "session shell" in lines[0], (case, lines)
        assert name not in lines[0], case
        # As an unset name does: a tier's own token kept.
        assert source(name, TIER_TOKEN)[0] == TIER_TOKEN, case
    assert source(None)[0] is None
    assert source(None, TIER_TOKEN)[0] == TIER_TOKEN
    token, err, lines = source(GOOD_NAME)
    assert (token, lines) == (TOKEN, [])
    assert NOTICE not in err

    # A log it cannot open costs the line, and prints nothing in its place.
    log.parent.rmdir()
    token, err, lines = source(BAD_NAMES["hyphen"])
    assert (token, lines) == (None, [])
    assert "no such file" not in err.lower() and NOTICE not in err


# --- resolve_bot_telegram_token and its callers --------------------------------


def _channel_bot(tmp_path: Path, name: str | None) -> Path:
    """A channel bot whose bot.conf names NAME, with a GOOD_NAME token in its .env."""
    root = tmp_path / "root"
    bot = root / "bots" / "b1"
    bot.mkdir(parents=True, exist_ok=True)
    conf = [f'export CLAUDLOBBY_ROOT="{root}"', "export FLEET_NAME=test-fleet", f'BOT_DIR="{bot}"', "export TELEGRAM_BOT_HANDLE=b1"]
    if name is not None:
        conf.append(f'export TELEGRAM_TOKEN_ENV_NAME="{name}"')
    (bot / "bot.conf").write_text("\n".join(conf) + "\n")
    (bot / ".env").write_text(f"{GOOD_NAME}={TOKEN}\n")
    return bot


def _lib_call(tmp_path: Path, call: str, bot: Path) -> subprocess.CompletedProcess:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", "-c", f'. "$1"; {call} "$2"', "_", str(LIB_COMMON), str(bot)],
        env=constructed_env(HOME=home),
        capture_output=True,
        text=True,
        timeout=60,
    )


@BAD
def test_the_resolver_reads_no_token_through_a_name_that_is_not_a_variable_name(tmp_path, name):
    r = _lib_call(tmp_path, "resolve_bot_telegram_token", _channel_bot(tmp_path, name))
    assert (r.returncode, r.stdout) == (0, "")
    assert len(_notices(r.stderr)) == 1, r.stderr
    assert name not in r.stderr
    # As an unset name does.
    assert _lib_call(tmp_path, "resolve_bot_telegram_token", _channel_bot(tmp_path, None)).stdout == ""


def test_the_resolver_still_reads_a_variable_name(tmp_path):
    r = _lib_call(tmp_path, "resolve_bot_telegram_token", _channel_bot(tmp_path, GOOD_NAME))
    assert (r.returncode, r.stdout) == (0, TOKEN)
    assert _notices(r.stderr) == []


# The resolver asked for its cause: `_lib_call` puts the bot dir last.
CAUSE = '_cause() { resolve_bot_telegram_token "$1" --cause; }; _cause'


@pytest.mark.parametrize("name", [GOOD_NAME, "TELEGRAM_BOT_TOKEN", None, "not-a-name"])
def test_the_resolver_takes_the_first_token_the_plugin_would_get(tmp_path, name):
    """The named variable, then the plugin's own name in a .env, then the channel folder."""
    bot = _channel_bot(tmp_path, name)
    with (bot / "bot.conf").open("a") as conf:
        conf.write(f'export TELEGRAM_STATE_DIR="{tmp_path}/channel"\n')
    (tmp_path / "channel").mkdir()
    (tmp_path / "channel" / ".env").write_text("TELEGRAM_BOT_TOKEN=channel\n")

    def resolved(env):
        (bot / ".env").write_text(env)
        assert _lib_call(tmp_path, CAUSE, bot).stdout == ("not_a_name" if name == "not-a-name" else "")
        return _lib_call(tmp_path, "resolve_bot_telegram_token", bot).stdout

    assert resolved(f"{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=own\n") == ("named" if name == GOOD_NAME else "own")
    assert resolved(f"{GOOD_NAME}=\nTELEGRAM_BOT_TOKEN=own\n") == "own"
    assert resolved(f"{GOOD_NAME}=\nTELEGRAM_BOT_TOKEN=\n") == "channel"
    # Alerts may be sent from another folder. bot.conf still names this bot's own.
    (tmp_path / "alerts").mkdir()
    (tmp_path / "alerts" / ".env").write_text("TELEGRAM_BOT_TOKEN=alerts\n")
    assert resolved(f"TELEGRAM_STATE_DIR={tmp_path}/alerts\n") == "channel"
    (tmp_path / "channel" / ".env").unlink()
    assert resolved(f"TELEGRAM_STATE_DIR={tmp_path}/alerts\n") == ""
    with (bot / "bot.conf").open("a") as conf:
        conf.write("export TELEGRAM_BOT_TOKEN=conf\n")
    assert resolved("TELEGRAM_BOT_TOKEN=own\n") == "conf"


#: What start-bot.sh writes into the env file its session sources, all of it.
SESSION_ENV = ('BOT_ENV_FILE="$BOT_DIR/.tmux-env"', "TGTOKEOF")
FOLDER = "TELEGRAM_STATE_DIR={}/{}\n"

#: (bot.conf's lines, the bot's .env, the folders that hold a token). "own" is the
#: bot's channel folder, "alerts" another one: a manager's .env may name it for alerts.
PLACES = {
    "nowhere": (FOLDER, "", []),
    "own-folder": (FOLDER, "", ["own"]),
    "own-folder-beside-empty-lines": (FOLDER, f"export {GOOD_NAME}=''\nexport TELEGRAM_BOT_TOKEN=''\n", ["own"]),
    "own-folder-while-env-names-alerts": (FOLDER, FOLDER.replace("{}/{}", "{}/alerts"), ["own"]),
    "alerts-folder-only": (FOLDER, FOLDER.replace("{}/{}", "{}/alerts"), ["alerts"]),
    "folder-named-in-env-only": ("", FOLDER.replace("{}/{}", "{}/alerts"), ["alerts"]),
    "named": (FOLDER, f"{GOOD_NAME}=named\n", ["own"]),
    "plugins-own-name": (FOLDER, "TELEGRAM_BOT_TOKEN=env\n", ["own"]),
    "plugins-own-name-exported": (FOLDER, "export TELEGRAM_BOT_TOKEN=env\n", ["own"]),
    "both-names": (FOLDER, f"{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\n", ["own"]),
    "named-in-bot-conf": (FOLDER + f"export {GOOD_NAME}=conf\n", f"export {GOOD_NAME}=''\n", []),
    "plugins-own-name-in-bot-conf": (FOLDER + "export TELEGRAM_BOT_TOKEN=conf\n", "TELEGRAM_BOT_TOKEN=env\n", []),
}


#: Lines a shell and parse_env_file read differently, and a channel file the plugin does.
UNSURE = {
    "two-commands": (FOLDER, f"export {GOOD_NAME}=named; export OTHER_KEY=x\n", []),
    "two-assignments": (FOLDER, f"export OTHER_KEY=x {GOOD_NAME}=named TELEGRAM_BOT_TOKEN=env\n", []),
    "command": (FOLDER, f"{GOOD_NAME}=$(echo named)\nexport TELEGRAM_BOT_TOKEN=`echo env`\n", []),
    "comment-for-a-value": (FOLDER, f"{GOOD_NAME}= # here\nTELEGRAM_BOT_TOKEN= # here\n", []),
    "another-variable": (FOLDER, f'{GOOD_NAME}="$NOT_SET"\nTELEGRAM_BOT_TOKEN=$NOT_SET\n', []),
    "removed-again": (FOLDER, f"{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\nunset {GOOD_NAME} TELEGRAM_BOT_TOKEN\n", []),
    "set-inside-a-value": (FOLDER, f'OTHER_KEY="${{{{{GOOD_NAME}:=named}}}}${{{{TELEGRAM_BOT_TOKEN:=env}}}}"\n', []),
    "after-a-hash": (FOLDER, f"export COLOR=#ff8800 {GOOD_NAME}=named TELEGRAM_BOT_TOKEN=env\n", []),
    "after-a-hash-and-a-command": (FOLDER, f"OTHER=a#b; export {GOOD_NAME}=named TELEGRAM_BOT_TOKEN=env\n", []),
    "a-quote-that-stays-open": (FOLDER, f'OTHER="a\\"\nexport {GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\nLAST="b"\n', []),
    "a-hash-that-hides-a-quote": (FOLDER, f"OTHER=a#it's\n{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\nLAST='\n", []),
    "quoted-separators": (FOLDER, f"{GOOD_NAME}=\"a;b\"\nexport TELEGRAM_BOT_TOKEN='a|b'\n", []),
    "set-by-arithmetic": (FOLDER, f'OTHER="$[{GOOD_NAME}=5]$[TELEGRAM_BOT_TOKEN=6]"\n', []),
    "stops-the-shell": (FOLDER, f'OTHER="${{{{NOPE:?stop}}}}"\n{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\n', []),
    "name-with-a-comment": (FOLDER, "OTHER_NAME=x\nTELEGRAM_TOKEN_ENV_NAME=OTHER_NAME # which\n", []),
    "name-from-another-variable": (FOLDER, 'N=OTHER_NAME\nOTHER_NAME=x\nTELEGRAM_TOKEN_ENV_NAME="$N"\n', []),
    "another-home": (FOLDER, "HOME={}/other\n", []),
    "channel-line-the-plugin-skips": (FOLDER, "", ["own:TELEGRAM_BOT_TOKEN=own\u2028"]),
    "over-two-lines": (FOLDER, f'OTHER_KEY="\n{GOOD_NAME}=named\nTELEGRAM_BOT_TOKEN=env\n"\n', []),
    "channel-export": (FOLDER, "", ["own:export TELEGRAM_BOT_TOKEN=own"]),
    "channel-quotes": (FOLDER, "", ['own:TELEGRAM_BOT_TOKEN=""']),
    "channel-quoted-token": (FOLDER, "", ['own:TELEGRAM_BOT_TOKEN="own"']),
    "channel-two-tokens": (FOLDER, "", ["own:TELEGRAM_BOT_TOKEN=own\nTELEGRAM_BOT_TOKEN=other"]),
    "channel-emptied-later": (FOLDER, "", ["own:TELEGRAM_BOT_TOKEN=own\nTELEGRAM_BOT_TOKEN="]),
    "channel-other-line-ends": (FOLDER, "", ["own:TELEGRAM_BOT_TOKEN=own\r"]),
}


#: A token that start-bot.sh exports and the session's own files then drop.
HANDED_DOWN = {
    "emptied-in-bot-conf": (FOLDER + f"export {GOOD_NAME}=''\n", f"{GOOD_NAME}=named\n", []),
    "another-name-in-env": (FOLDER, "TELEGRAM_TOKEN_ENV_NAME=OTHER_NAME\nOTHER_NAME=other\n", []),
}


@pytest.mark.parametrize("name", [GOOD_NAME, "TELEGRAM_BOT_TOKEN", None])
@pytest.mark.parametrize("place", [*PLACES, *UNSURE, *HANDED_DOWN])
def test_the_resolver_finds_the_token_the_session_start_bot_writes_would_give_the_plugin(tmp_path, name, place):
    """Asked of start-bot.sh itself: its own lines write the env file, a shell
    sources it, and the plugin takes TELEGRAM_BOT_TOKEN from there, else the first
    one in the .env of the channel folder named there."""
    conf, env, folders = {**PLACES, **UNSURE, **HANDED_DOWN}[place]
    bot = _channel_bot(tmp_path, name)
    with (bot / "bot.conf").open("a") as f:
        f.write(conf.format(tmp_path, "own"))
    (bot / ".env").write_text(env.format(tmp_path))
    for held in folders:
        folder, _, text = held.partition(":")
        (tmp_path / folder).mkdir()
        (tmp_path / folder / ".env").write_bytes((text or f"TELEGRAM_BOT_TOKEN={folder}").encode() + b"\n")

    (tmp_path / "home").mkdir()
    # What a program the session starts finds: a variable no file exports does not reach it.
    ask = 'echo ==\n%s bash -c \'. "$1"; exec env\' _ "$BOT_ENV_FILE" || :\n'
    r = subprocess.run(
        ["bash", "-c", '. "$1"; load_bot_conf "$2"; BOT_DIR="$2"\n_NATIVE_ADMISSION_PYTHON=$(command -v python3)\n'
         + _block("_sb_load_env() {", '_sb_load_env "${_sb_reader[@]}" || exit 7') + _block(*START_BOT_READ)
         + _block(*SESSION_ENV) + ask % "" + ask % 'env -i PATH="$PATH" HOME="$HOME"', "_", str(LIB_COMMON), str(bot)],
        env=constructed_env(HOME=tmp_path / "home"), capture_output=True, text=True, timeout=60)
    plugin = []  # what it gets from a tmux server this start creates, and from one already there
    for said in r.stdout.split("==\n")[1:]:
        found = dict(line.split("=", 1) for line in said.splitlines() if line.startswith("TELEGRAM_"))
        held = Path(found.get("TELEGRAM_STATE_DIR") or tmp_path / "none") / ".env"
        # The plugin's own rule, line by line: the first one that matches.
        lines = held.read_bytes().decode().split("\n") if held.exists() else []
        own = next((m[1] for line in lines if (m := re.fullmatch(r"TELEGRAM_BOT_TOKEN=([^\r\n\u2028\u2029]*)", line))), "")
        plugin.append(found.get("TELEGRAM_BOT_TOKEN") or own)

    state = _lib_call(tmp_path, "bot_token_state", bot).stdout
    if place in UNSURE:
        assert state == "unknown"
        return
    assert len(plugin) == 2, r.stderr
    assert _lib_call(tmp_path, "resolve_bot_telegram_token", bot).stdout == plugin[0]
    assert state == ("unknown" if plugin[0] != plugin[1] else "token" if plugin[0] else "none")
    if place in PLACES:
        assert bool(plugin[0]) is (place not in ("nowhere", "alerts-folder-only")
                                   and (name == GOOD_NAME or place != "named-in-bot-conf"))


def test_asking_for_the_token_state_is_no_error_under_an_error_trap(tmp_path):
    """bash 3.2 fires the trap inside a command substitution, and start-bot.sh records each one."""
    bot = _channel_bot(tmp_path, GOOD_NAME)
    with (bot / "bot.conf").open("a") as f:
        f.write(FOLDER.format(tmp_path, "own"))
    (bot / ".env").write_text(f"export {GOOD_NAME}=''\n")
    (tmp_path / "own").mkdir()
    (tmp_path / "own" / ".env").write_text("OTHER=x\n")
    r = _lib_call(tmp_path, "set -Eeuo pipefail; trap 'echo trapped' ERR; bot_token_state", bot)
    assert (r.stdout, r.returncode) == ("none", 0), r.stderr


def test_a_named_token_only_the_caller_has_is_not_known_to_be_the_bots(tmp_path):
    bot = _channel_bot(tmp_path, GOOD_NAME)
    with (bot / "bot.conf").open("a") as f:
        f.write(FOLDER.format(tmp_path, "own"))
    (bot / ".env").write_text("")
    assert _lib_call(tmp_path, f"export {GOOD_NAME}=caller; bot_token_state", bot).stdout == "unknown"
    (bot / ".env").write_text(f"export {GOOD_NAME}=''\n")
    assert _lib_call(tmp_path, f"export {GOOD_NAME}=caller; bot_token_state", bot).stdout == "none"


@pytest.mark.parametrize("line", ["A=a#b", "A=1 # note", "# MY_TOKEN here", "  ", "export A='x; $y'", 'A="$HOME/x"', "A=${HOME}/x", "MY_TOKENS=a"])
def test_an_ordinary_line_does_not_hide_that_there_is_no_token(tmp_path, line):
    bot = _channel_bot(tmp_path, GOOD_NAME)
    with (bot / "bot.conf").open("a") as f:
        f.write(FOLDER.format(tmp_path, "own"))
    (bot / ".env").write_text(line + "\n")
    assert _lib_call(tmp_path, "bot_token_state", bot).stdout == "none"


@BAD
def test_the_resolver_names_the_cause_for_a_name_that_is_not_a_variable_name(tmp_path, name):
    """With --cause the resolver prints `not_a_name` in place of a token, for
    the daily check's reason (#2975), and nothing that repeats the name."""
    r = _lib_call(tmp_path, CAUSE, _channel_bot(tmp_path, name))
    assert (r.returncode, r.stdout) == (0, "not_a_name")
    assert name not in r.stdout + r.stderr


@pytest.mark.parametrize("name", [GOOD_NAME, None], ids=["variable-name", "unset"])
def test_the_resolver_names_no_cause_for_a_variable_name_or_none(tmp_path, name):
    """--cause prints nothing for a variable name, never the token it names,
    and nothing for no name."""
    r = _lib_call(tmp_path, CAUSE, _channel_bot(tmp_path, name))
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")


@BAD
def test_bridge_state_reads_a_name_that_is_not_a_variable_name_as_no_token(tmp_path, name):
    r = _lib_call(tmp_path, "bridge_state", _channel_bot(tmp_path, name))
    assert (r.stdout, r.returncode) == ("no_token", 1)
    assert len(_notices(r.stderr)) == 1 and name not in r.stderr, r.stderr
    unset = _lib_call(tmp_path, "bridge_state", _channel_bot(tmp_path, None))
    assert (unset.stdout, unset.returncode) == ("no_token", 1)


# --- one case ------------------------------------------------------------------


def test_the_three_reads_run_one_case_that_refuses_what_the_loader_refuses():
    found = {
        path.name: [line.strip() for line in path.read_text().splitlines() if line.strip().startswith("[0123456789]*|")]
        for path in (START_BOT, LIB_COMMON)
    }
    assert found == {"start-bot.sh": [CASE_PATTERN, CASE_PATTERN], "lib-common.sh": [CASE_PATTERN]}
    # The pattern refuses a non-empty name exactly when the loader's
    # SHELL_IDENT_RE does (each read skips an empty one before its case, as unset).
    alternatives = CASE_PATTERN[:-1].split("|")
    chars = string.printable + "é"
    for name in [*chars, *(f"A{c}" for c in chars), *(f"{c}A" for c in chars), "TELEGRAM_TOKEN_X", *BAD_NAMES.values()]:
        refused = any(fnmatch.fnmatchcase(name, alternative) for alternative in alternatives)
        assert refused == (SHELL_IDENT_RE.match(name) is None), repr(name)
