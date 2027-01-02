"""Two starts of a bot in a row that were cut off before it was ready page once (start_cut_off).

A start leaves its mark, state/pane-send/<socket>--<session>.starting, until its own first
input is in. The next start that finds the mark counts one in data/.start-cut-off. At two it
raises the critical alert (emit_failure_alert: a plane event, the manager's pane, Telegram)
and goes on. The line that removes the mark removes the count.

Each Claude start runs start-bot.sh's own text from the marker assignment to the next part
after the old session is closed and, when it gets that far, the line that removes the mark.
Stubbed as in test_launch_refused.py; the alert's plane event lands on a served scratch
plane and its Telegram send on the tg-post stub.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from claudlobby.plane.db import connect_ro
from tests.conftest import constructed_env, read_fleet_events
from tests.test_launch_refused import PRELUDE, START_BOT, _rig
from tests.test_maintenance_jobs import _captured, _native_fixture
from tests.test_plane_events_door import _serving

RECORDED = 'bot_tmux() { case "$*" in *kill-session*) echo "old session closed" >> "$RECORD" ;; esac; }\n'


def _text():
    """The lines at the mark, and the line that removes it."""
    source = START_BOT.read_text()
    start = source.index('_starting="$CLAUDLOBBY_ROOT/state/pane-send/')
    end = source.index('rm -f "${_starting:-}"')
    return source[start:source.index("# A turn a restart cut off.", start)], source[end:source.index("\n", end) + 1]


def _starts(tmp_path, scratch_plane_env, causes, *, bot="worker", prelude=""):
    """One start per cause, each cut off before its first input is in, except one that ends in
    " ready". Returns what was recorded during each, the alerts of the plane and Telegram."""
    root, worker, _cli = _rig(tmp_path)
    native, record, folder = _native_fixture(tmp_path), tmp_path / "record", worker.parent / bot
    (folder / "data").mkdir(exist_ok=True)
    at_the_mark, removes_it = _text()
    during = []
    with _serving(root, scratch_plane_env) as socket:
        for cause in causes:
            record.write_text("")
            env = constructed_env(
                **scratch_plane_env(root, socket=socket), FLEET_NAME="tf", BOT_ID=bot, BOT_DIR=folder, NATIVE=native,
                RECORD=record, TG_CAPTURE=tmp_path / "tg-capture", TMUX_SOCKET=f"{bot}-socket", TMUX_SESSION=bot,
                TMUX_TMPDIR=tmp_path / "tmux", _provider="claude", _native_mode="fresh", _start_cause=cause.split()[0])
            script = PRELUDE + RECORDED + prelude + at_the_mark + (removes_it if cause.endswith(" ready") else "")
            run = subprocess.run(["bash", "-c", script], env=env, cwd=folder, capture_output=True, text=True,
                                 timeout=120)
            assert (run.returncode, run.stderr) == (0, "")
            during.append(record.read_text().splitlines())
    conn = connect_ro(root / "state" / "plane" / "plane.db")
    try:
        severities = conn.execute("SELECT severity FROM events WHERE event = 'start_cut_off'").fetchall()
    finally:
        conn.close()
    events = [json.loads(line) for line in read_fleet_events(root).splitlines()]
    assert not [e for e in events if e["type"] == "script_error"]
    alerts = [(e["bot"], e["source"], e["data"]) for e in events if e["type"] == "start_cut_off"]
    assert [row[0] for row in severities] == ["critical"] * len(alerts)
    return during, alerts, [line.split("|", 2)[2] for line in _captured(tmp_path).splitlines()]


def _says(bot):
    return (f"{bot}'s last two starts were cut off before the bot was ready, and it is being started again now: "
            "look for the cause at the end of logs/startup.log in its folder.")


@pytest.mark.parametrize(("causes", "pages"), [
    (["unattributed", "boot", "watchdog", "unattributed", "boot"], [2]),
    (["boot", "boot", "boot ready", "boot", "boot", "boot"], [2, 5]),
    (["boot", "boot ready", "boot", "boot", "boot"], [4]),
    *[(["boot", "boot", ordered, "boot", "boot"], [4])
      for ordered in ("operator", "self", "rolling", "weekly", "update")],
    (["boot", "retry", "retry", "retry", "boot"], [4]),
], ids=["once", "again-after-a-start-that-got-through", "one-that-got-through-ends-the-count", "operator", "self",
        "rolling", "weekly", "update", "silent-while-systemd-retries"])
def test_two_starts_cut_off_in_a_row_page_once(tmp_path, scratch_plane_env, causes, pages):
    during, alerts, sent = _starts(tmp_path, scratch_plane_env, causes)
    says = _says("worker")
    typed = f"pane lead-socket lead: [FLEET-ALERT] start_cut_off: {says}"
    assert during == [["old session closed", *([typed] if n in pages else [])] for n in range(len(causes))]
    assert alerts == [("fleet", "alert", {"reason": says, "bots": ["worker"]})] * len(pages)
    assert sent == [f"FLEET ALERT [start_cut_off]: {says}"] * len(pages)


def test_a_lead_whose_own_starts_are_cut_off_pages_by_the_record_and_telegram(tmp_path, scratch_plane_env):
    """Its window is closed at that moment, so nothing is typed and the start goes on."""
    during, alerts, sent = _starts(tmp_path, scratch_plane_env, ["boot"] * 3, bot="lead",
                                   prelude="check_tmux_session() { return 1; }\n")
    assert during == [["old session closed"]] * 3
    assert alerts == [("fleet", "alert", {"reason": _says("lead"), "bots": ["lead"]})]
    assert sent == [f"FLEET ALERT [start_cut_off]: {_says('lead')}"]
