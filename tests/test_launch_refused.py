"""A start whose native launch refuses pages once per reason (#2713).

When `_native-session launch` refuses to continue the retained session it
prints `native continuation unavailable: <reason>` and exits non-zero, and
start-bot.sh exits 3, so systemd retries the start every 5 seconds. The start
still exits 3, and now raises the critical native_launch_refused alert
(emit_failure_alert: a plane event, the manager's pane, Telegram) naming the way
out, `claudlobby --fleet FLEET bot start BOT --fresh`, which runs as written on a
host with several fleets. data/.launch-refused holds the reason it was raised
for, so a retry refused for the same reason raises nothing, and a launch that
succeeds removes it.

The launch runs here from start-bot.sh's own text, from its comment through the
line that adds the session flag, with lib-common sourced and the ERR trap
installed as the start installs it (a failing command raises a critical
script_error). Stubbed: the claudlobby CLI (it refuses with the reason the case names, or
launches), the manager's session check and the two calls beneath the
manager-pane send. The alert's plane event lands on a served scratch plane and
its Telegram send on the tg-post stub.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

from claudlobby.plane.db import connect_ro
from tests.conftest import _write_exec, constructed_env, read_fleet_events
from tests.test_maintenance_jobs import _captured, _native_fixture
from tests.test_plane_events_door import _serving

REPO = Path(__file__).resolve().parent.parent
START_BOT = REPO / "claudlobby" / "_runtime_scripts" / "start-bot.sh"
SID = "00000000-0000-4000-8000-000000000001"

# Stands in for the claudlobby CLI: refuses as `_native-session launch` does
# when LAUNCH_REFUSES names a reason, exits 1 printing nothing when
# LAUNCH_SILENT is set, and otherwise launches a fresh session.
CLI_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$CLI_CALLS"
if [ -n "${LAUNCH_SILENT:-}" ]; then exit 1; fi
if [ -n "${LAUNCH_REFUSES:-}" ]; then
    printf 'native continuation unavailable: %s\n' "$LAUNCH_REFUSES" >&2
    exit 6
fi
printf 'fresh\t%s\n' "$SID"
"""

PRELUDE = r"""
. "$NATIVE/lib-common.sh"
set -Eeuo pipefail
install_error_trap "$BOT_DIR"
check_tmux_session() { return 0; }
bot_tmux() { return 0; }
pane_send_verified() { printf 'pane %s %s: %s\n' "$1" "$2" "$3" >> "$RECORD"; }
"""


def _launch_text() -> str:
    """start-bot.sh from the launch's comment through the line that adds the
    session flag, then a line that prints the flags the launch chose."""
    source = START_BOT.read_text()
    start = source.index("# Resolve only the retained native identity")
    end = source.index("\n", source.index("\nCLAUDE_FLAGS=", start) + 1) + 1
    return source[start:end] + 'printf "launched%s\\n" "$CLAUDE_FLAGS"\n'


def _rig(tmp_path):
    root = tmp_path / "root"
    lead, worker = root / "runtime" / "bots" / "lead", root / "runtime" / "bots" / "worker"
    (worker / "data").mkdir(parents=True)
    lead.mkdir(parents=True)
    (lead / "bot.conf").write_text('export MANAGER_TMUX="lead"\nexport MANAGER_TMUX_SOCKET="lead-socket"\n'
                                   'export TELEGRAM_GROUP_CHAT_ID="-100123"\n')
    cli = tmp_path / "bin" / "claudlobby"
    cli.parent.mkdir()
    _write_exec(cli, CLI_STUB)
    return root, worker, cli


def _starts(tmp_path, scratch_plane_env, cases, tail=""):
    """Run the launch once per case: a refusal's reason, "" for a launch that
    succeeds, or None for one that prints nothing, then ``tail`` after a launch
    that succeeds. Returns each run, the record of
    pane sends, the plane's native_launch_refused events and their severities,
    the Telegram capture and the marker after each run."""
    root, worker, cli = _rig(tmp_path)
    native = _native_fixture(tmp_path)
    record = tmp_path / "record"
    marker = worker / "data" / ".launch-refused"
    runs, markers = [], []
    with _serving(root, scratch_plane_env) as socket:
        for case in cases:
            env = constructed_env(
                **scratch_plane_env(root, socket=socket), FLEET_NAME="tf", BOT_ID="worker",
                BOT_DIR=worker, CLAUDLOBBY_CLI=cli, NATIVE=native,
                RECORD=record, TG_CAPTURE=tmp_path / "tg-capture", CLI_CALLS=tmp_path / "cli-calls",
                SID=SID, TMUX_SOCKET="worker-socket", TMUX_TMPDIR=tmp_path / "tmux",
                **({"LAUNCH_SILENT": "1"} if case is None else {"LAUNCH_REFUSES": case} if case else {}))
            runs.append(subprocess.run(["bash", "-c", PRELUDE + _launch_text() + tail], env=env, cwd=worker,
                                       capture_output=True, text=True, timeout=120))
            markers.append(marker.read_text() if marker.exists() else None)
    conn = connect_ro(root / "state" / "plane" / "plane.db")
    try:
        severities = [row[0] for row in conn.execute(
            "SELECT severity FROM events WHERE event = 'native_launch_refused'")]
    finally:
        conn.close()
    events = [json.loads(line) for line in read_fleet_events(root).splitlines()]
    return (runs, record.read_text().splitlines() if record.exists() else [],
            [e for e in events if e["type"] == "native_launch_refused"], severities,
            _captured(tmp_path), markers)


def _alert(reason: str) -> str:
    return (f"worker cannot start: {reason}. It stays down while its service manager retries. "
            "A person decides whether to start it on a new conversation from its saved handoff: "
            "claudlobby --fleet tf bot start worker --fresh")


def test_retries_refused_for_one_reason_page_once_and_a_new_reason_pages_again(
        tmp_path, scratch_plane_env):
    adoption = "older bot needs explicit native session adoption"
    changed = "native transcript changed before continuation launch"
    runs, record, alerts, severities, sent, markers = _starts(
        tmp_path, scratch_plane_env, [adoption, adoption, adoption, changed, "", adoption])
    first, second = (f"native continuation unavailable: {r}" for r in (adoption, changed))
    # Every refused start still exits 3, so the service manager keeps retrying it,
    # and the launch's own line still reaches the journal.
    assert [run.returncode for run in runs] == [3, 3, 3, 3, 0, 3], [run.stderr for run in runs]
    for run, reason in zip(runs, [first, first, first, second, None, first]):
        if reason is not None:
            assert reason in run.stderr.splitlines()
            assert "launched" not in run.stdout
    # The marker holds the reason last raised, and the launch that succeeded removed it.
    assert markers == [first + "\n"] * 3 + [second + "\n", None, first + "\n"]
    assert runs[4].stdout.splitlines() == [f"launched --session-id {SID} --system-prompt-snapshot off"]
    # One page per reason: the three retries for the first reason raised one, the
    # changed reason one, and the first reason again after a launch that succeeded one.
    reasons = [_alert(first), _alert(second), _alert(first)]
    assert [(e["bot"], e["source"], e["data"]) for e in alerts] == [
        ("fleet", "alert", {"reason": r, "bots": ["worker"]}) for r in reasons]
    assert severities == ["critical"] * 3
    assert [(chat, text) for chat, _state, text in (line.split("|", 2) for line in sent.splitlines())] == [
        ("-100123", f"FLEET ALERT [native_launch_refused]: {r}") for r in reasons]
    assert record == [f"pane lead-socket lead: [FLEET-ALERT] native_launch_refused: {r}" for r in reasons]


def test_a_launch_that_prints_no_reason_still_pages(tmp_path, scratch_plane_env):
    runs, _record, alerts, _severities, sent, markers = _starts(tmp_path, scratch_plane_env, [None, None])
    reason = "the launch exited 1 and printed no reason"
    assert [run.returncode for run in runs] == [3, 3]
    assert markers == [reason + "\n"] * 2
    assert [e["data"] for e in alerts] == [{"reason": _alert(reason), "bots": ["worker"]}]
    assert len(sent.splitlines()) == 1


def test_a_refused_launch_raises_its_alert_and_no_script_error(tmp_path, scratch_plane_env):
    """A refusal is an expected outcome, never a script fault. The ERR trap is inherited
    into a command substitution and fires there even when an || outside handles the
    failure (measured on bash 3.2), so neither the launch nor the marker read may fail
    inside one: each would add a critical script_error to every refused retry. The first
    refusal after a clean launch finds no marker. A real fault after the launch line
    still raises its script_error: the start keeps its trap."""
    adoption = "older bot needs explicit native session adoption"
    runs, _record, alerts, _severities, _sent, markers = _starts(
        tmp_path, scratch_plane_env, ["", adoption], tail="sh -c 'exit 7'\n")
    assert [run.returncode for run in runs] == [7, 3]
    assert markers == [None, f"native continuation unavailable: {adoption}\n"]
    assert len(alerts) == 1
    events = [json.loads(line) for line in read_fleet_events(tmp_path / "root").splitlines()]
    assert [e["data"]["exit_code"] for e in events if e["type"] == "script_error"] == [7]
