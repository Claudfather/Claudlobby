"""A bot known to have no Telegram token ends both start-up waits at once.

start-bot.sh waits for the bridge (wait_bridge_ready_state) and `bot start` waits
for start-bot.sh's log (wait_bridge_ready). Neither can end well without a token,
and waiting brings none. A token that could not be read is not known to be
missing, and a slow bridge has one: both keep the whole wait.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from tests.conftest import constructed_env
from tests.test_telegram_token_env_name import GOOD_NAME, LIB_COMMON, _channel_bot

FENCE = "RR_FENCE_1_b1"
MISSING_LINE = "BRIDGE_MISSING no_token — escalated tmux-first; keepalive owns heal"
STATE_WAIT = 'wait_bridge_ready_state "$2" 1 "" "$(resolve_bot_telegram_token "$2" 2>/dev/null)"'
LOG_WAIT = f'wait_bridge_ready "$2" 1 {FENCE}'

as_user = pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file no one may read")


@pytest.fixture
def bot(tmp_path):
    """A channel bot whose token is in no tier; each test changes what it needs."""
    bot = _channel_bot(tmp_path, GOOD_NAME)
    (bot / ".env").unlink()
    (tmp_path / "home").mkdir()
    yield bot
    for path in (bot, tmp_path / "home", bot / ".env", bot / "bot.conf"):
        if path.exists():
            path.chmod(0o700)


def lib(tmp_path, bot, script):
    r = subprocess.run(["bash", "-c", f'. "$1"; {script}', "_", str(LIB_COMMON), str(bot)],
                       env=constructed_env(HOME=tmp_path / "home"), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return r


def wait(tmp_path, bot, call):
    """(exit status, printed state, outcome, how many times it waited) of one wait."""
    log = bot / "logs" / "startup.log"
    log.parent.mkdir()
    log.write_text(f"t {FENCE}\nt {MISSING_LINE}\n")
    naps = tmp_path / "naps"
    naps.touch()
    r = lib(tmp_path, bot, 'sleep() { echo >> "$HOME/../naps"; command sleep "$1"; }; '
            f'{call} > "$HOME/../state" && rc=0 || rc=$?; echo "$rc ${{WAIT_BRIDGE_READY_OUTCOME:-none}}"')
    rc, outcome = r.stdout.split()
    return int(rc), (tmp_path / "state").read_text(), outcome, len(naps.read_text())


def no_tier(tmp_path, bot):
    """No .env anywhere."""


def other_keys(tmp_path, bot):
    (bot / ".env").write_text("OTHER_KEY=x\n")


def empty_value(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=\n")


def no_name(tmp_path, bot):
    _channel_bot(tmp_path, None)


def unreadable_file(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=x\n")
    (bot / ".env").chmod(0)


def unreadable_empty_file(tmp_path, bot):
    (bot / ".env").touch(mode=0)


def unsearchable_folder(tmp_path, bot):
    (tmp_path / "home" / ".env").write_text(f"{GOOD_NAME}=x\n")
    (tmp_path / "home").chmod(0o600)


def dangling_link(tmp_path, bot):
    (bot / ".env").symlink_to(tmp_path / "not-mounted" / ".env")


def not_a_file(tmp_path, bot):
    (bot / ".env").mkdir()


def unreadable_conf(tmp_path, bot):
    (bot / "bot.conf").chmod(0)


MISSING = [no_tier, other_keys, empty_value, no_name]
UNKNOWN = [pytest.param(unreadable_file, marks=as_user), pytest.param(unreadable_empty_file, marks=as_user),
           pytest.param(unsearchable_folder, marks=as_user), dangling_link, not_a_file,
           pytest.param(unreadable_conf, marks=as_user)]


def missing(tmp_path, bot):
    return lib(tmp_path, bot, 'if bot_token_missing "$2"; then echo yes; else echo no; fi').stdout.strip()


@pytest.mark.parametrize("case", MISSING)
def test_a_token_no_readable_tier_gives_is_missing(tmp_path, bot, case):
    case(tmp_path, bot)
    assert missing(tmp_path, bot) == "yes"


@pytest.mark.parametrize("case", UNKNOWN)
def test_a_token_that_cannot_be_read_is_not_known_to_be_missing(tmp_path, bot, case):
    case(tmp_path, bot)
    assert missing(tmp_path, bot) == "no"


def test_a_token_that_is_there_is_not_missing(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=x\n")
    assert missing(tmp_path, bot) == "no"


def test_start_up_does_not_wait_for_a_missing_token(tmp_path, bot):
    assert wait(tmp_path, bot, STATE_WAIT) == (1, "no_token", "none", 0)


def test_bot_start_does_not_wait_for_a_missing_token(tmp_path, bot):
    assert wait(tmp_path, bot, LOG_WAIT) == (1, "", "no_token", 0)


@as_user
def test_start_up_keeps_its_wait_for_a_token_that_cannot_be_read(tmp_path, bot):
    unreadable_file(tmp_path, bot)
    rc, state, _, naps = wait(tmp_path, bot, STATE_WAIT)
    assert (rc, state) == (1, "no_token") and naps


@as_user
def test_bot_start_keeps_its_wait_for_a_token_that_cannot_be_read(tmp_path, bot):
    unreadable_file(tmp_path, bot)
    rc, _, outcome, naps = wait(tmp_path, bot, LOG_WAIT)
    assert (rc, outcome) == (1, "none") and naps


def test_start_up_keeps_its_wait_for_a_slow_bridge(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=x\n")
    rc, state, _, naps = wait(tmp_path, bot, STATE_WAIT)
    assert (rc, state) == (1, "no_bridge") and naps


def test_bot_start_does_not_take_a_dark_bridge_for_a_missing_token(tmp_path, bot):
    call = 'sed -i.old s/no_token/no_bridge/ "$2/logs/startup.log"; ' + LOG_WAIT
    rc, _, outcome, naps = wait(tmp_path, bot, call)
    assert (rc, outcome) == (1, "none") and naps


def test_bot_start_ignores_a_missing_token_logged_by_an_earlier_start(tmp_path, bot):
    call = f'printf "t {FENCE}\\n" >> "$2/logs/startup.log"; ' + LOG_WAIT
    rc, _, outcome, naps = wait(tmp_path, bot, call)
    assert (rc, outcome) == (1, "none") and naps
