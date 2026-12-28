"""resolve_alert_target resolves the alert chat and its SENDER as one pair (#1771).

The defect: the env supplied the chat (a fleet timer's composed
TELEGRAM_GROUP_CHAT_ID) and the token came from whichever bot a scan found
first. On one fleet that bot was not in the fleet chat, so every fleet alert
failed with `chat not found` for two months while a token-only check called
it healthy. The pair now comes from ONE source, and a chat with no sender is
REFUSED — loudly, naming what to set — never paired with a guessed token.

Driven through the real lib-common in a constructed env, so no ambient chat
id or token from a bot session can leak in. Chat ids are obvious fakes.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.conftest import (
    _write_exec,
    constructed_env,
    read_fleet_events,
)
from tests.test_maintenance_jobs import _native_fixture
from tests.test_plane_events_door import _serving

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "claudlobby/_runtime_scripts"

CHAT_A = "-1001111111111"
CHAT_B = "-1002222222222"
CHAT_ESC = "-1003333333333"


def _bot(bots_dir: Path, name: str, chat: str | None, state_dir: bool = True) -> Path:
    d = bots_dir / name
    d.mkdir(parents=True)
    lines = [f'export TELEGRAM_BOT_HANDLE="{name}"']
    if chat:
        lines.append(f'export TELEGRAM_GROUP_CHAT_ID="{chat}"')
    if state_dir:
        lines.append(
            f'export TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-{name}"'
        )
    (d / "bot.conf").write_text("\n".join(lines) + "\n")
    return d


def _resolve(tmp_path: Path, bots_dir: Path, scope: str = "fleet", *, published="", **env) -> dict:
    script = (
        f'. "{LIB}/lib-common.sh"; _published_alert_members="$1"; resolve_alert_target "{bots_dir}" {scope}; '
        'printf "chat=%s\\nstate=%s\\nsrc=%s\\nrefusal=%s\\n" '
        '"$_alert_chat_id" "$_alert_state_dir" "$_alert_target_src" "$_alert_refusal"'
    )
    r = subprocess.run(
        ["bash", "-c", script, "resolve", published],
        env=constructed_env(
            HOME=tmp_path / "home", CLAUDLOBBY_ROOT=tmp_path / "root", **env
        ),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    got = dict(line.split("=", 1) for line in r.stdout.splitlines())
    got["log"] = r.stderr
    return got


def _home_state(tmp_path: Path, bot: str) -> str:
    return str(tmp_path / "home" / ".claude" / "channels" / f"telegram-{bot}")


# --- the required case: an env chat no bot is in --------------------------------


def test_the_refusal_sends_nothing_and_the_row_says_why(tmp_path, *, scratch_plane_env):
    root = tmp_path / "root"
    native = _native_fixture(tmp_path)
    bots = root / "runtime" / "bots"
    _bot(bots, "alpha", CHAT_B)
    capture = tmp_path / "tg-capture"
    env = constructed_env(
        HOME=tmp_path / "home",
        TG_CAPTURE=capture,
        TELEGRAM_GROUP_CHAT_ID=CHAT_A,
        **scratch_plane_env(root, initialize=True),
    )
    driver = (
        f'. "{native}/lib-common.sh"; emit_failure_alert "{bots}" probe_alert "a probe"'
    )
    with _serving(root, scratch_plane_env) as socket:
        r = subprocess.run(
            ["bash", "-c", driver], env={**env, "PLANE_SOCKET": str(socket)},
            capture_output=True, text=True, timeout=300
        )
    assert r.returncode == 0, r.stderr
    assert not capture.exists(), "the refused pair must send NOTHING"
    rows = [json.loads(line) for line in read_fleet_events(root).splitlines()]
    failed = [row["data"] for row in rows if row["type"] == "alert_delivery_failed"]
    assert len(failed) == 1, rows
    assert failed[0]["exit"] == 2 and failed[0]["target"] == "refused", failed[0]
    assert (
        "TELEGRAM_GROUP_CHAT_ID from the environment has no sender"
        in failed[0]["detail"]
    )


# --- the env chat's partners ----------------------------------------------------


def test_an_env_chat_pairs_with_the_bot_whose_own_chat_it_is(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    _bot(bots, "alpha", CHAT_B)  # first in scan order, but not in the chat
    _bot(bots, "beta", CHAT_A)
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert got["chat"] == CHAT_A
    assert got["state"] == _home_state(tmp_path, "beta"), got
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+bot:beta"
    assert got["refusal"] == ""


def test_a_moved_bots_leftover_dir_does_not_send_its_old_fleets_alerts(tmp_path):
    # move-bot keeps the source runtime dir unless --cleanup-source. A leftover that
    # sorts first would pair the fleet chat with a bot that may have left the group.
    bots = tmp_path / "root" / "runtime" / "bots"
    _bot(bots, "alpha", CHAT_A)  # moved to another fleet; its old dir remains
    _bot(bots, "beta", CHAT_A)
    (tmp_path / "root" / "fleet.yaml").write_text("fleet:\n  manager: beta\n  bots:\n    beta:\n")
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+bot:beta", got


def test_a_state_dir_set_beside_the_env_chat_is_the_pair(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    _bot(bots, "alpha", CHAT_B)
    got = _resolve(
        tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A, TELEGRAM_STATE_DIR="/sender/dir"
    )
    assert (got["chat"], got["state"]) == (CHAT_A, "/sender/dir")
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+TELEGRAM_STATE_DIR"


def test_the_equality_search_never_crosses_fleets(tmp_path):
    # A bot in ANOTHER fleet whose chat matches must not become the sender: that
    # would page this fleet's alert into another fleet's group.
    root = tmp_path / "root"
    mine = root / "local" / "f1" / "runtime" / "bots"
    _bot(mine, "alpha", CHAT_B)
    _bot(root / "local" / "f2" / "runtime" / "bots", "beta", CHAT_A)
    got = _resolve(tmp_path, mine, scope="any", TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert got["src"] == "refused", got


# --- the escalation chat: only its declared partner ----------------------------


def test_the_escalation_chat_without_its_partner_is_refused_naming_it(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    # Neither a bot whose own chat IS the escalation chat nor a TELEGRAM_STATE_DIR
    # in the env may stand in for the declared partner.
    _bot(bots, "alpha", CHAT_ESC)
    got = _resolve(
        tmp_path,
        bots,
        FLEET_PULSE_ESCALATION_CHAT_ID=CHAT_ESC,
        TELEGRAM_GROUP_CHAT_ID=CHAT_ESC,
        TELEGRAM_STATE_DIR="/some/bot/dir",
    )
    assert got["chat"] == "" and got["state"] == "", got
    assert got["src"] == "refused"
    assert "set FLEET_PULSE_ESCALATION_STATE_DIR" in got["refusal"]
    assert "fleet_pulse.escalation_state_dir" in got["refusal"]


# --- no env chat: one bot supplies both ----------------------------------------


def test_no_env_chat_takes_both_halves_from_one_scanned_bot(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    _bot(bots, "alpha", CHAT_B)
    got = _resolve(tmp_path, bots)
    assert (got["chat"], got["state"]) == (CHAT_B, _home_state(tmp_path, "alpha"))
    assert got["src"] == "scan:bot:alpha"


# --- the token rides only the session's own pair --------------------------------

# Records which token tg-post was handed, then succeeds.
TOKEN_STUB = (
    '#!/bin/bash\nprintf "%s\\n" "${TELEGRAM_BOT_TOKEN:-<empty>}" >> "$TG_CAPTURE"\n'
)


def _token_seen(tmp_path: Path) -> str:
    root = tmp_path / "root"
    native = _native_fixture(tmp_path)
    _write_exec(native / "tg-post.sh", TOKEN_STUB)
    bots = root / "runtime" / "bots"
    if not bots.exists():
        _bot(bots, "alpha", CHAT_B)
    capture = tmp_path / "tg-capture"
    full = constructed_env(
        HOME=tmp_path / "home",
        TG_CAPTURE=capture,
        CLAUDLOBBY_ROOT=root,
        TELEGRAM_BOT_TOKEN="ambient-session-token",
        PLANE_EMIT_DISABLED="1",
    )
    driver = (
        f'. "{native}/lib-common.sh"; emit_failure_alert "{bots}" probe_alert "a probe"'
    )
    r = subprocess.run(
        ["bash", "-c", driver], env=full, capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stderr
    return capture.read_text().strip()


def test_a_scanned_pair_never_rides_an_ambient_token(tmp_path):
    # The pair came from bot alpha: the token must be alpha's (tg-post reads it
    # from alpha's state dir), never the session's own.
    assert _token_seen(tmp_path) == "<empty>"


# --- the sender is the fleet manager (#3127) ----------------------------------------


def _member(tmp_path: Path, bots_dir: Path, name: str, chat: str, *, manager: str,
            handle: bool = True, token: bool = True) -> None:
    """A bot.conf of the composed shape: every bot's MANAGER_TMUX names the fleet
    manager, so bot_is_manager is true for that bot only. ``token``: its channel
    state dir holds the .env tg-post reads its token from."""
    d = bots_dir / name
    d.mkdir(parents=True)
    lines = [f'export BOT_ID="{name}"', f'export MANAGER_TMUX="{manager}"']
    if handle:
        lines.append(f'export TELEGRAM_BOT_HANDLE="{name}"')
    lines += [f'export TELEGRAM_GROUP_CHAT_ID="{chat}"',
              f'export TELEGRAM_STATE_DIR="$HOME/.claude/channels/telegram-{name}"']
    (d / "bot.conf").write_text("\n".join(lines) + "\n")
    if token:
        channel = Path(_home_state(tmp_path, name))
        channel.mkdir(parents=True)
        (channel / ".env").write_text("TELEGRAM_BOT_TOKEN=8888888:AAAAAAAAAAAAAAAAAAAA\n")


def test_workers_that_sort_before_the_manager_still_alert_from_it(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    for name in ("zulu", "alpha", "beta"):
        _member(tmp_path, bots, name, CHAT_A, manager="zulu")
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert (got["chat"], got["state"]) == (CHAT_A, _home_state(tmp_path, "zulu")), got
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+manager:zulu"
    assert "alert-sender" not in got["log"], got["log"]


def test_with_no_env_chat_the_scanned_chat_is_sent_from_the_manager_too(tmp_path):
    bots = tmp_path / "root" / "runtime" / "bots"
    _member(tmp_path, bots, "alpha", CHAT_A, manager="zulu")
    _member(tmp_path, bots, "zulu", CHAT_A, manager="zulu")
    got = _resolve(tmp_path, bots)
    assert (got["chat"], got["state"]) == (CHAT_A, _home_state(tmp_path, "zulu")), got
    assert got["src"] == "scan:manager:zulu"


@pytest.mark.parametrize(("env", "src", "state"), [
    ({"FLEET_PULSE_ESCALATION_CHAT_ID": CHAT_ESC, "FLEET_PULSE_ESCALATION_STATE_DIR": "/declared/sender"},
     "env:FLEET_PULSE_ESCALATION_CHAT_ID+FLEET_PULSE_ESCALATION_STATE_DIR", "/declared/sender"),
    ({"TELEGRAM_STATE_DIR": "/own/sender"}, "env:TELEGRAM_GROUP_CHAT_ID+TELEGRAM_STATE_DIR",
     "/own/sender"),
], ids=["escalation-override", "pair-set-in-the-environment"])
def test_a_declared_pair_still_wins_over_the_manager(tmp_path, env, src, state):
    bots = tmp_path / "root" / "runtime" / "bots"
    _member(tmp_path, bots, "zulu", CHAT_A, manager="zulu")
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A, **env)
    assert (got["src"], got["state"]) == (src, state), got


@pytest.mark.parametrize(("manager", "why"), [
    ({"handle": False}, "zulu is not a Telegram channel bot"),
    ({"chat": CHAT_B}, "zulu is not in this alert chat"),
    ({"token": False}, "the channel state dir of zulu holds no .env"),
], ids=["not-a-channel-bot", "in-another-chat", "no-token-file"])
def test_a_manager_that_cannot_send_leaves_the_alert_to_the_first_bot_by_name_and_says_why(
        tmp_path, manager, why):
    bots = tmp_path / "root" / "runtime" / "bots"
    _member(tmp_path, bots, "zulu", manager.get("chat", CHAT_A), manager="zulu",
            handle=manager.get("handle", True), token=manager.get("token", True))
    _member(tmp_path, bots, "beta", CHAT_A, manager="zulu")
    _member(tmp_path, bots, "alpha", CHAT_A, manager="zulu")
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert (got["chat"], got["state"]) == (CHAT_A, _home_state(tmp_path, "alpha")), got
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+bot:alpha"
    assert ("alert-sender: alpha sends this fleet alert, not the fleet manager: " + why
            in got["log"]), got["log"]
    assert CHAT_A not in got["log"] and CHAT_B not in got["log"], "a log line names no chat id"


def test_with_no_token_file_anywhere_the_manager_still_sends(tmp_path):
    # Its send then fails at tg-post, naming the missing token, as any did before.
    bots = tmp_path / "root" / "runtime" / "bots"
    _member(tmp_path, bots, "alpha", CHAT_A, manager="zulu", token=False)
    _member(tmp_path, bots, "zulu", CHAT_A, manager="zulu", token=False)
    got = _resolve(tmp_path, bots, TELEGRAM_GROUP_CHAT_ID=CHAT_A)
    assert got["src"] == "env:TELEGRAM_GROUP_CHAT_ID+manager:zulu", got


def test_the_manager_is_found_when_no_byte_gets_into_a_file(tmp_path):
    """#2484: the alert about a full disk needs its chat and its sender too.

    BASH_COMPAT=5.0: a here-document is a temporary file, as in the bash 3.2 that
    macOS ships.
    """
    fleet = tmp_path / "root" / "local" / "f1"
    bots = fleet / "runtime" / "bots"
    for name in ("alpha", "beta", "zulu"):
        _member(tmp_path, bots, name, CHAT_A, manager="zulu")
    # alpha is not in the roster, so it does not send, though it is found first.
    (fleet / "fleet.yaml").write_text("fleet:\n  bots:\n    beta:\n    zulu:\n")
    full = tmp_path / "full-disk"  # bash reads it before the script
    full.write_text("trap '' XFSZ\nulimit -S -f 0\n")
    got = _resolve(tmp_path, tmp_path / "root" / "runtime" / "bots", "any",
                   BASH_ENV=full, BASH_COMPAT="5.0")
    assert (got["chat"], got["src"]) == (CHAT_A, "scan:manager:zulu"), got


def test_an_unpublished_first_directory_cannot_choose_the_chat_or_sender(tmp_path):
    bots = tmp_path / "bots"
    _bot(bots, "alpha", CHAT_A)
    _bot(bots, "beta", CHAT_B)
    _bot(bots, "gamma", CHAT_A, state_dir=False)
    selected = _resolve(tmp_path, bots, published="beta\ngamma")
    assert selected["chat"] == CHAT_B and selected["state"] == _home_state(tmp_path, "beta")
    refused = _resolve(tmp_path, bots, published="gamma")
    assert not refused["chat"] and not refused["state"] and refused["refusal"]
    explicit = _resolve(tmp_path, bots, "any", published="gamma", FLEET_PULSE_ESCALATION_CHAT_ID=CHAT_ESC,
                        FLEET_PULSE_ESCALATION_STATE_DIR="/explicit")
    assert explicit["chat"] == CHAT_ESC and explicit["state"] == "/explicit"
