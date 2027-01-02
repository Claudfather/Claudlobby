"""A start looks for its bot's ready line twice a second, and gives up at its limit to the second.

start-bot.sh writes the line to logs/startup.log. The start that waits for it (wait_bridge_ready in
lib-common.sh, for `bot start`, `fleet start` and a restart) reads that file again after each wait. It counts
its waits and reads no clock, so the stand-in for `sleep` below is all that moves time here, and it notes how
long each wait was asked to be.
"""

from __future__ import annotations

import subprocess

import pytest

from tests.conftest import constructed_env
from tests.test_telegram_token_env_name import LIB_COMMON

FENCE = "RR_FENCE_1_b1"
#: What start-bot.sh logs when a bot is ready: one with a channel, and one without.
READY = {"channel": "BRIDGE_READY — Telegram poller up", "no_handle": "READY — non-channel bot, no poller to await"}
HALF = "0.5"

# $2 the bot's folder, $3 the file the waits are noted in, $4 the limit in seconds, $5 which line ends the wait,
# $6 that line, $7 the number of the wait during which start-bot.sh writes it (empty: never).
WAIT = f"""
bot=$2 naps=$3 line=$6 during=$7
sleep() {{
    echo "$1" >> "$naps"
    [ "$(($(wc -l < "$naps")))" != "$during" ] || echo "t $line" >> "$bot/logs/startup.log"
}}
if wait_bridge_ready "$bot" "$4" {FENCE} "$5"; then rc=0; else rc=$?; fi
echo "$rc ${{WAIT_BRIDGE_READY_OUTCOME:-none}}"
"""


def wait(tmp_path, limit, kind="channel", during=""):
    """(exit status, outcome, how long each wait was asked to be) of one wait whose log holds only the fence at first."""
    bot, naps = tmp_path / "bot", tmp_path / "naps"
    (bot / "logs").mkdir(parents=True)
    (bot / "logs" / "startup.log").write_text(f"t {FENCE}\n")
    (tmp_path / "home").mkdir()
    naps.touch()
    r = subprocess.run(["bash", "-c", '. "$1"\n' + WAIT, "_", str(LIB_COMMON), str(bot), str(naps), str(limit), kind,
                        READY[kind], str(during)],
                       env=constructed_env(HOME=tmp_path / "home"), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    rc, outcome = r.stdout.split()
    return int(rc), outcome, naps.read_text().split()


@pytest.mark.parametrize("limit", [1, 7, 10])
def test_a_wait_that_sees_no_ready_line_ends_at_its_limit_to_the_second(tmp_path, limit):
    """Half a second at a time, so a limit that three does not divide is no longer rounded up, as 7 was to 9."""
    assert wait(tmp_path, limit) == (1, "none", [HALF] * (2 * limit))


@pytest.mark.parametrize("kind, outcome", [("channel", "bridge"), ("no_handle", "session")])
def test_a_ready_line_ends_the_wait_half_a_second_after_it_is_written_at_the_latest(tmp_path, kind, outcome):
    """For a bot with a channel and for one without: the line comes during the third wait, and the look after it finds it."""
    assert wait(tmp_path, 7, kind, during=3) == (0, outcome, [HALF] * 3)


# As WAIT, for a bot that never gets ready and whose log holds a line ($6) that makes the wait look further each
# time: $7 is that further look (a function of lib-common.sh), replaced here by one that notes each call in $8 and
# decides nothing.
SIDE_LOOK = f"""
bot=$2 naps=$3 looks=$8
sleep() {{ echo "$1" >> "$naps"; }}
eval "$7() {{ echo look >> $looks; $9; }}"
echo "t $6" >> "$bot/logs/startup.log"
if wait_bridge_ready "$bot" "$4" {FENCE} "$5"; then rc=0; else rc=$?; fi
echo "$rc ${{WAIT_BRIDGE_READY_OUTCOME:-none}}"
"""


@pytest.mark.parametrize("line, look, answers", [
    ("BRIDGE_MISSING no_token — escalated", "bot_token_state", "echo unknown"),
    ("FIRST_USE a screen", "bot_first_use", "true"),
])
def test_the_looks_that_start_other_programs_keep_their_pace_of_three_seconds(tmp_path, line, look, answers):
    """A bot that never gets ready is read twice a second, and asked about its token or its first-use screen only at
    every sixth look, the first included, and at the last: at 0, 3, 6 and 7 seconds of a limit of 7, so the wait
    never ends without having asked why."""
    bot, naps, looks = tmp_path / "bot", tmp_path / "naps", tmp_path / "looks"
    (bot / "logs").mkdir(parents=True)
    (bot / "logs" / "startup.log").write_text(f"t {FENCE}\n")
    (tmp_path / "home").mkdir()
    naps.touch()
    looks.touch()
    r = subprocess.run(["bash", "-c", '. "$1"\n' + SIDE_LOOK, "_", str(LIB_COMMON), str(bot), str(naps), "7", "channel",
                        line, look, str(looks), answers],
                       env=constructed_env(HOME=tmp_path / "home"), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["1", "none"]
    assert naps.read_text().split() == [HALF] * 14 and looks.read_text().split() == ["look"] * 4
