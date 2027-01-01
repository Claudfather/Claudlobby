"""A bot known to have no Telegram token ends both start-up waits at once, and
`bot start` says so.

start-bot.sh waits for the bridge (wait_bridge_ready_state) and `bot start` waits
for start-bot.sh's log (wait_bridge_ready). Neither can end well without a token,
and waiting brings none. A token that could not be read is not known to be
missing, and a slow bridge has one: both keep the whole wait.
"""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

from claudlobby import update_services
from tests.conftest import constructed_env
from tests.fixtures.current_runtime import current_runtime as cold  # noqa: F401
from tests.test_bot_operations import _worker_cli
from tests.test_telegram_token_env_name import GOOD_NAME, LIB_COMMON
from tests.test_telegram_token_env_name import _channel_bot as _named_bot

FENCE = "RR_FENCE_1_b1"
MISSING_LINE = "BRIDGE_MISSING no_token — escalated tmux-first; keepalive CANNOT heal this one"
# Limits of several waits, so that one given up partway is seen: here the first
# waits one second at a time, the second half a second (14 waits to its limit of 7).
STATE_WAIT = 'wait_bridge_ready_state "$2" 7 "" "$(resolve_bot_telegram_token "$2" 2>/dev/null)"'
LOG_WAIT = f'wait_bridge_ready "$2" 7 {FENCE}'

as_user = pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file no one may read")


def _channel_bot(tmp_path, name):
    """A channel bot with a channel folder of its own, as the composer gives each one."""
    bot = _named_bot(tmp_path, name)
    with (bot / "bot.conf").open("a") as conf:
        conf.write(f'export TELEGRAM_STATE_DIR="{tmp_path}/channel"\n')
    return bot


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
    """(exit status, printed state, outcome, how many times it waited) of one wait.

    Only a wait moves its clock, one second each, so a slow machine changes nothing."""
    log = bot / "logs" / "startup.log"
    log.parent.mkdir()
    log.write_text(f"t {FENCE}\nt {MISSING_LINE}\n")
    naps = tmp_path / "naps"
    naps.touch()
    r = lib(tmp_path, bot, 'naps="$HOME/../naps"; sleep() { echo >> "$naps"; }; '
            'date() { if [ "$*" = +%s ]; then echo $(($(wc -l < "$naps"))); else command date "$@"; fi; }; '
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


def line_only_a_shell_reads(tmp_path, bot):
    (bot / ".env").write_text(f"export {GOOD_NAME}=x; export OTHER_KEY=x\n")


def not_a_file(tmp_path, bot):
    (bot / ".env").mkdir()


def channel_folder_token(tmp_path, bot):
    (tmp_path / "channel").mkdir()
    (tmp_path / "channel" / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")


def unreadable_channel_file(tmp_path, bot):
    channel_folder_token(tmp_path, bot)
    (tmp_path / "channel" / ".env").chmod(0)


def no_channel_folder_named(tmp_path, bot):
    _named_bot(tmp_path, GOOD_NAME)
    (bot / ".env").unlink()


def unreadable_conf(tmp_path, bot):
    (bot / "bot.conf").chmod(0)


MISSING = [no_tier, other_keys, empty_value, no_name]
UNKNOWN = [pytest.param(unreadable_file, marks=as_user), pytest.param(unreadable_empty_file, marks=as_user),
           pytest.param(unsearchable_folder, marks=as_user), dangling_link, not_a_file, line_only_a_shell_reads,
           pytest.param(unreadable_channel_file, marks=as_user), no_channel_folder_named,
           pytest.param(unreadable_conf, marks=as_user)]


def state(tmp_path, bot):
    return lib(tmp_path, bot, 'bot_token_state "$2"').stdout


@pytest.mark.parametrize("case", MISSING)
def test_a_token_no_place_holds_is_missing(tmp_path, bot, case):
    case(tmp_path, bot)
    assert state(tmp_path, bot) == "none"


@pytest.mark.parametrize("case", UNKNOWN)
def test_a_token_that_cannot_be_read_is_not_known_to_be_missing(tmp_path, bot, case):
    case(tmp_path, bot)
    assert state(tmp_path, bot) == "unknown"


def named_token(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=x\n")


@pytest.mark.parametrize("case", [named_token, channel_folder_token])
def test_a_token_that_is_there_is_not_missing(tmp_path, bot, case):
    case(tmp_path, bot)
    assert state(tmp_path, bot) == "token"


@pytest.mark.parametrize("name", [GOOD_NAME, "TELEGRAM_BOT_TOKEN"])
def test_a_token_of_the_caller_is_not_the_bots(tmp_path, bot, name):
    _channel_bot(tmp_path, name)
    (bot / ".env").unlink()
    r = lib(tmp_path, bot, 'export TELEGRAM_BOT_TOKEN=x TELEGRAM_STATE_DIR=/x; bot_token_state "$2"')
    assert r.stdout == "none"


def test_the_bots_own_env_is_where_a_missing_token_belongs(tmp_path, bot):
    """The composer leaves an empty line there, read last: it hides a token set for the whole host."""
    (tmp_path / "home" / ".env").write_text(f"{GOOD_NAME}=x\n")
    (bot / ".env").write_text(f"export {GOOD_NAME}=''\n")
    assert state(tmp_path, bot) == "none"
    (bot / ".env").write_text(f"export {GOOD_NAME}='x'\n")
    assert state(tmp_path, bot) == "token"


def test_a_bot_meant_to_have_no_token_is_ready_without_one(tmp_path, bot):
    """Another bot's token changes nothing."""
    channel_folder_token(tmp_path, bot)
    (tmp_path / "channel").rename(tmp_path / "another-bots-channel")
    assert state(tmp_path, bot) == "none"
    with (bot / "bot.conf").open("a") as conf:
        conf.write("EXPECT_NO_TOKEN=1\n")
    # Nor does one that the host's .env holds for other bots.
    (tmp_path / "home" / ".env").write_text("TELEGRAM_BOT_TOKEN=x\n")
    assert wait(tmp_path, bot, STATE_WAIT) == (0, "no_token", "none", 0)


def test_start_up_does_not_wait_for_a_missing_token(tmp_path, bot):
    assert wait(tmp_path, bot, STATE_WAIT) == (1, "no_token", "none", 0)


@pytest.mark.parametrize("token, state", [("", "no_token"), ("x", "no_bridge")])
def test_a_start_that_ends_without_a_bridge_records_no_script_error(tmp_path, bot, token, state):
    """start-bot.sh's own lines after its launch, under its error trap: macOS's bash runs that inside a substitution
    too, where newer versions don't. The poller of the session before has ended, and the sign-in record is damaged."""
    text = LIB_COMMON.with_name("start-bot.sh").read_text()
    start = text.index('if _bstate="$(')
    lines = [text[start:text.index("\nfi\n", start) + 3]]
    lines += [next(line for line in text.splitlines() if line.strip().startswith(name))
              for name in ('_auth_cache_note="$(', '_bridge_out="$(')]
    (tmp_path / "channel").mkdir()
    (tmp_path / "home" / ".claude").mkdir()
    (tmp_path / "home" / ".claude" / "mcp-needs-auth-cache.json").write_text("{")
    script = "\n".join(lines)
    r = lib(tmp_path, bot, f"""set -euo pipefail; true & wait $!; echo $! > "{tmp_path}/channel/bot.pid"
        errors="$HOME/errors"; emit_script_error() {{ echo "$*" >> "$errors"; }}; install_error_trap "$2"
        check_tmux_session() {{ return 0; }}; emit_failure_alert() {{ :; }}
        BOT_DIR=$2 _rc_timeout_s=0 _session_pid="" _pretoken={token} TMUX_SESSION=b TMUX_SOCKET=b
        {f'echo "export {GOOD_NAME}=x" > "$2/.env"' if token else ":"}
        {script}
        echo "$_bstate $_wait_rc ${{_auth_cache_note%% *}} $_bridge_out"; if [ -e "$errors" ]; then cat "$errors"; fi""")
    assert r.stdout == f"{state} 1 AUTH_CACHE_UNKNOWN missing:{state}\n", r.stderr


def test_bot_start_does_not_wait_for_a_missing_token(tmp_path, bot):
    assert wait(tmp_path, bot, LOG_WAIT) == (1, "", "no_token", 0)


@as_user
def test_start_up_keeps_its_wait_for_a_token_that_cannot_be_read(tmp_path, bot):
    unreadable_file(tmp_path, bot)
    assert wait(tmp_path, bot, STATE_WAIT) == (1, "no_token", "none", 7)


@as_user
def test_bot_start_keeps_its_wait_for_a_token_that_cannot_be_read(tmp_path, bot):
    unreadable_file(tmp_path, bot)
    assert wait(tmp_path, bot, LOG_WAIT) == (1, "", "none", 14)


def test_start_up_keeps_its_wait_for_a_slow_bridge(tmp_path, bot):
    (bot / ".env").write_text(f"{GOOD_NAME}=x\n")
    assert wait(tmp_path, bot, STATE_WAIT) == (1, "no_bridge", "none", 7)


def test_bot_start_does_not_take_a_dark_bridge_for_a_missing_token(tmp_path, bot):
    call = 'sed -i.old s/no_token/no_bridge/ "$2/logs/startup.log"; ' + LOG_WAIT
    assert wait(tmp_path, bot, call) == (1, "", "none", 14)


def test_bot_start_ignores_a_missing_token_logged_by_an_earlier_start(tmp_path, bot):
    call = f'printf "t {FENCE}\\n" >> "$2/logs/startup.log"; ' + LOG_WAIT
    assert wait(tmp_path, bot, call) == (1, "", "none", 14)


def native_ready(tmp_path, bot):
    """What the native readiness check answers once start-bot.sh has logged a missing token."""
    with (bot / "bot.conf").open("a") as conf:
        conf.write(f'TMUX_TMPDIR="{tmp_path}"\n')
    (bot / "logs").mkdir()
    (bot / "logs" / "startup.log").write_text(f"t {FENCE}\nt {MISSING_LINE}\n")
    return subprocess.run(["bash", "-c", '. "$1"; svc_activation_bot_ready "$2" "$3" 0 "$4" "$5"', "_",
                           str(LIB_COMMON.with_name("supervisor.sh")), str(tmp_path / "root"), str(bot), FENCE,
                           str(tmp_path)],
                          env=constructed_env(HOME=tmp_path / "home"), capture_output=True, text=True, timeout=60)


def test_the_native_readiness_check_names_a_missing_token(tmp_path, bot):
    r = native_ready(tmp_path, bot)
    assert (r.returncode, r.stdout) == (0, "no-token\n"), r.stderr


@as_user
def test_the_native_readiness_check_does_not_name_a_token_that_cannot_be_read(tmp_path, bot):
    unreadable_file(tmp_path, bot)
    r = native_ready(tmp_path, bot)
    assert (r.returncode, r.stdout) == (1, ""), r.stderr


@pytest.mark.parametrize("action", ["start", "restart"])
def test_the_person_is_told_the_token_is_missing_and_what_to_do(cold, monkeypatch, capsys, action):  # noqa: F811
    worker = _worker_cli(cold, monkeypatch, capsys)
    if action == "start":
        worker.host.states[worker.native.target] = "enabled loaded inactive"
    worker.native.readiness = "no-token"
    failed = worker.call("bot", action, "worker", expected=6)
    assert failed["error"]["code"] == "unavailable"
    assert failed["error"]["message"] == "worker has no Telegram token, so no Telegram message can reach it"
    assert failed["error"]["hint"] == (
        f"in {worker.root / 'runtime/bots/worker/.env'}, give the token to the variable that "
        "telegram.token_env names for worker in fleet.yaml, in place of its empty line if there is one "
        "(with no token_env there, choose a name for it, and once the token is in place add it to fleet.yaml "
        "and run claudlobby config apply); then run bot stop worker --now and bot start worker")
    assert failed["data"]["native_outcome"] == "unknown" and failed["data"]["target"] == worker.native.target


def test_a_host_update_does_not_take_a_missing_token_for_ready(tmp_path):
    row = {"target": "worker", "bot_binding": [str(tmp_path), "worker", str(tmp_path)]}
    native = SimpleNamespace(call=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="no-token", stderr=""))
    (unit := tmp_path / "worker.service").write_text("[Service]\n")
    with pytest.raises(update_services.UpdateError, match="original start remains pending"):
        update_services._wait_bot_readiness({"readiness": {"ceiling": 1, "token": FENCE}}, row, native, tmp_path, unit)
