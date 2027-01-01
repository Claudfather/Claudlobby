"""Tests for `bridge_bringup_verify` (lib-common.sh) — #453 Tier-1, PR4 (Phase 3b/3c).

start-bot.sh calls this once post-boot to prove the Telegram bridge came up. It
NEVER bounces (keepalive owns the heal ladder — Fork F1=b); it polls bridge_state,
then on a terminal non-up state logs / marks / escalates so a silently-dark bridge
is loud at bring-up. `bridge_state` and `emit_failure_alert` are stubbed so these
pin the state->action mapping and the data/.bridge-down marker lifecycle
deterministically, without a live bridge or a real escalation. The dark-poller test below instead
checks both gate settings against a private Plane with the real alert path.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import constructed_env, read_fleet_events
from tests.fixtures.channel_mcp_log import capture, write_log
from tests.plane_fixtures import F, plane_root
from tests.test_plane_events_door import _door_env, _serving

LIB_COMMON = Path(__file__).resolve().parent.parent / "claudlobby/_runtime_scripts" / "lib-common.sh"


def _verify(bot_dir: Path, *, state: str, timeout: int = 1):
    """Stub bridge_state->`state` and emit_failure_alert->append-to-alerts.log,
    then run `bridge_bringup_verify <bot_dir> <bots_dir> <timeout>`.

    Returns (verdict, marker_exists, alert_count)."""
    alerts = bot_dir.parent / "alerts.log"
    script = (
        '. "$1"\n'
        # bridge_state stub: ignore the dir, print the fixed state, succeed only on up.
        'bridge_state() { printf "%s" "$STUB_STATE"; [ "$STUB_STATE" = up ] && return 0 || return 1; }\n'
        # emit_failure_alert stub: record one line per escalation (the reason, then the bots it is about).
        'emit_failure_alert() { printf "%s | %s\\n" "$3" "${*:4}" >> "$STUB_ALERTS"; }\n'
        'bridge_bringup_verify "$2" "$3" "$4"\n'
    )
    # An up bridge is ready only once its channel decision reads registered
    # (#2423): HOME is the test's own, where a test that wants `ready` writes one.
    home = bot_dir.parent.parent / "home"
    env = {**os.environ, "STUB_STATE": state, "STUB_ALERTS": str(alerts),
           "HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache")}
    proc = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "_",
            str(LIB_COMMON),
            str(bot_dir),
            str(bot_dir.parent),
            str(timeout),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    marker = bot_dir / "data" / ".bridge-down"
    alert_count = len(alerts.read_text().splitlines()) if alerts.exists() else 0
    return proc.stdout.strip(), marker.exists(), alert_count


def _mk_bot(tmp_path):
    bot = tmp_path / "bots" / "b1"
    bot.mkdir(parents=True)
    return bot


def test_up_returns_ready_no_alert(tmp_path):
    bot = _mk_bot(tmp_path)
    write_log(tmp_path / "home", bot, capture("registered"))
    verdict, marker, alerts = _verify(bot, state="up")
    assert verdict == "ready"
    assert not marker
    assert alerts == 0


def test_up_clears_stale_marker(tmp_path):
    """A leftover .bridge-down from a prior dark bring-up is cleared unconditionally
    once the bridge reads up — the clear-on-up contract."""
    bot = _mk_bot(tmp_path)
    (bot / "data").mkdir()
    (bot / "data" / ".bridge-down").write_text("")
    write_log(tmp_path / "home", bot, capture("registered"))
    verdict, marker, alerts = _verify(bot, state="up")
    assert verdict == "ready"
    assert not marker  # cleared
    assert alerts == 0


def test_no_bridge_marks_and_escalates(tmp_path):
    bot = _mk_bot(tmp_path)
    verdict, marker, alerts = _verify(bot, state="no_bridge", timeout=1)
    assert verdict == "missing:no_bridge"
    assert marker  # durable marker dropped for keepalive's later heal
    assert alerts == 1  # escalated once (tmux-first via emit_failure_alert)


@pytest.mark.parametrize("state", ["no_bridge", "not_mine", "no_token"])
def test_each_alert_is_raised_with_the_bots_name(tmp_path, state):
    bot = _mk_bot(tmp_path)
    assert _verify(bot, state=state)[2] == 1
    assert (bot.parent / "alerts.log").read_text().endswith(" | b1\n")


@pytest.mark.parametrize("heal", ["0", "1"], ids=["manual", "automatic"])
def test_dark_poller_alert_matches_the_heal_setting(tmp_path, scratch_plane_env, heal):
    root = plane_root(tmp_path)
    bot = _mk_bot(root / "local" / F / "runtime")
    (bot / "bot.conf").write_text(
        "TELEGRAM_BOT_HANDLE=b1\nTELEGRAM_TOKEN_ENV_NAME=B1_TG_TOKEN\n"
        f'TELEGRAM_STATE_DIR="{bot}/telegram"\n'
    )
    (bot / ".env").write_text("B1_TG_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")
    with _serving(root, scratch_plane_env) as sock:
        env = _door_env(root, scratch_plane_env=scratch_plane_env, PLANE_SOCKET=str(sock),
                        OBSERVABILITY_BRIDGE_HEAL=heal)
        result = subprocess.run(
            ["bash", "-c",
             '. "$1" || exit 1; bridge_state "$2" || true; echo; bridge_bringup_verify "$2" "$3" 0',
             "_", LIB_COMMON, bot, bot.parent],
            capture_output=True, text=True, timeout=20, env=env, check=True,
        )
    assert result.stdout.splitlines() == ["no_bridge", "missing:no_bridge"], result.stderr
    rows = [json.loads(line) for line in read_fleet_events(root).splitlines()]
    [alert] = [row for row in rows if row["type"] == "bridge_down"]
    reason = alert["data"]["reason"]
    assert alert["data"]["bots"] == ["b1"]
    assert "b1 Telegram bridge down at bring-up" in reason
    if heal == "1":
        assert "keepalive will bounce" in reason
    else:
        assert "dark until restart" in reason
        assert "keepalive will" not in reason


BRIDGE_HEAL_OFF = "keepalive does NOT heal this one: bridge_heal is off, so inbound stays dark until a restart"
CACHE_UNKNOWN = (". No restart helps if the auth cache is armed, which could NOT be determined:"
                 " see the AUTH_CACHE_UNKNOWN line above")
HEAL_ON = "export OBSERVABILITY_BRIDGE_HEAL=1"


@pytest.mark.parametrize("verdict, conf, given, says", [
    ("no_bridge", HEAL_ON, {}, "keepalive owns heal"),
    ("no_bridge", "export OBSERVABILITY_BRIDGE_HEAL=0", {}, BRIDGE_HEAL_OFF),
    ("no_bridge", "", {}, BRIDGE_HEAL_OFF),
    ("no_bridge", "", {"OBSERVABILITY_BRIDGE_HEAL": "1"}, BRIDGE_HEAL_OFF),
    ("not_mine", HEAL_ON, {}, "keepalive does NOT heal this one yet: another session holds the poller, and keepalive"
                              " restarts this bot once that one exits"),
    ("not_mine", "", {}, "keepalive does NOT heal this one: bridge_heal is off, so inbound stays dark until the session"
                         " that holds the poller exits and this bot is restarted"),
    ("no_bridge", HEAL_ON, {"_first_use": "FIRST_USE — its window waits"},
     "keepalive CANNOT heal this one: see the FIRST_USE line above"),
    ("no_bridge", HEAL_ON, {"_auth_cache_armed": "null"}, "keepalive owns heal" + CACHE_UNKNOWN),
    ("no_bridge", "", {"_auth_cache_armed": "null"}, BRIDGE_HEAL_OFF + CACHE_UNKNOWN),
    ("no_bridge", HEAL_ON, {"_auth_cache_armed": "true"},
     "keepalive CANNOT heal this one: see the AUTH_CACHE_ARMED line above"),
], ids=["on", "off", "unset", "only-in-an-env-file", "not-mine", "not-mine-off", "first-use", "on-cache-unknown",
        "unset-cache-unknown", "cache-armed"])
def test_the_start_log_promises_only_a_heal_that_keepalive_makes(tmp_path, verdict, conf, given, says):
    """start-bot.sh's own lines for the verdict (#1613): keepalive's _bridge_heal reads the same gate, from bot.conf
    alone. The start has read the .env files too, so a value there is in its environment."""
    lines = LIB_COMMON.with_name("start-bot.sh").read_text().split("IFS=$'\\t' read -r _bridge_verdict ")[1]
    log = tmp_path / "startup.log"
    (tmp_path / "bot.conf").write_text(f"{conf}\n")
    env = constructed_env(LOG=log, BOT_DIR=tmp_path, _bridge_out=f"missing:{verdict}", **given)
    script = "set -euo pipefail\n. \"$1\"\nts_iso() { echo NOW; }\nIFS=$'\\t' read -r _bridge_verdict "
    script += lines.split("\nesac\n")[0] + "\nesac\n"
    subprocess.run(["bash", "-c", script, "_", LIB_COMMON], env=env, check=True, timeout=30)
    assert log.read_text() == f"NOW BRIDGE_MISSING {verdict} — escalated tmux-first; {says}\n"


def test_no_token_escalates_without_marker(tmp_path):
    """no_token is a config issue (token unset) — escalate once, but no marker
    churn (bouncing/healing can't fix a missing token)."""
    bot = _mk_bot(tmp_path)
    verdict, marker, alerts = _verify(bot, state="no_token", timeout=1)
    assert verdict == "missing:no_token"
    assert not marker
    assert alerts == 1


def test_no_token_canary_marker_exempts(tmp_path):
    """#608: a declared throwaway/canary (EXPECT_NO_TOKEN=1 in bot.conf) has no
    token by design — the no_token bring-up alert would be pure noise, so it is
    suppressed and the verdict is expected:no_token, not missing:no_token."""
    bot = _mk_bot(tmp_path)
    (bot / "bot.conf").write_text("export EXPECT_NO_TOKEN=1\n")
    verdict, marker, alerts = _verify(bot, state="no_token", timeout=1)
    assert verdict == "expected:no_token"
    assert not marker
    assert alerts == 0  # the whole point — no fleet alert for an intentional throwaway


def test_no_token_marker_must_be_one(tmp_path):
    """The marker is exact: EXPECT_NO_TOKEN=0 (or any non-1 value) is a real bot,
    so a missing token still escalates — a stray 0 cannot silence a genuine fault."""
    bot = _mk_bot(tmp_path)
    (bot / "bot.conf").write_text("export EXPECT_NO_TOKEN=0\n")
    verdict, marker, alerts = _verify(bot, state="no_token", timeout=1)
    assert verdict == "missing:no_token"
    assert alerts == 1


def test_unknown_is_silent(tmp_path):
    """unknown = ownership unprovable (EACCES / non-Linux) — never actionable."""
    bot = _mk_bot(tmp_path)
    verdict, marker, alerts = _verify(bot, state="unknown", timeout=1)
    assert verdict == "unknown"
    assert not marker
    assert alerts == 0


def test_no_handle_is_silent(tmp_path):
    """A bot with no Telegram handle is not a channel bot — nothing to verify."""
    bot = _mk_bot(tmp_path)
    verdict, marker, alerts = _verify(bot, state="no_handle")
    assert verdict == "no_handle"
    assert not marker
    assert alerts == 0
