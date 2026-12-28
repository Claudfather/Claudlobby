"""`fleet status` says when a bot is restarting for an update and when its turn needs a look (#2206, #1361).

A bot that an update has taken down read as `down`, which invites a start, though the update brings
it back itself. A bot that hung in the middle of a turn read as `working`, one whose turn ended on an
error as `idle`. `state` now says `restarting`, and `turn` names the other two. Whether a turn is quiet
is the pulse's verdict alone: its newest `activity_stuck` row, for as long as the marks it was judged
by stand. The last test drives the REAL sweep, so the row and its reader can't drift apart.
"""

from __future__ import annotations

import json
import subprocess
import time
from unittest.mock import patch
from uuid import uuid4

import pytest

from claudlobby import leave_alone, planned_restart
from claudlobby.brief import plane_session
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.fleet_events import fleet_event_request
from claudlobby.status import (_check_tmux_sessions, collect_fleet_status, format_bot_detail, format_json,
                               format_table)
from tests.plane_fixtures import F
from tests.test_activity_stuck_no_turn import _age
from tests.test_fleet_pulse_events_plane import _await, needs_tmux
from tests.test_keepalive_silent import HOUR, MIN, Fleet
from tests.test_status import _land_heartbeats, mock_fleet, mock_paths, no_color  # noqa: F401

MARKS = {"last_tool_call_epoch": ".last-tool-call", "last_no_turn_epoch": ".last-no-turn",
         "observed_since_epoch": ".observed-since", "spawn_epoch": ".spawn"}


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class Team:
    """alice and bob on a throwaway plane, alice's session up unless told otherwise."""

    def __init__(self, fleet, paths):
        self.fleet, self.paths, self.now = fleet, paths, int(time.time())
        self.folder = paths.bot_runtime("alice")
        (self.folder / "data").mkdir(parents=True)
        (self.folder / "bot.conf").write_text("BOT_SERVICE=com.test.alice\n")

    def mark(self, name, ago, text=""):
        path = self.folder / "data" / name
        path.write_text(text)
        _age(path, self.now, ago)

    def marks(self, **ago):
        """The marks a verdict is made from, by the names in the pulse's row, and that row's data."""
        for key, name in MARKS.items():
            if key in ago:
                self.mark(name, ago[key])
        return {key: self.now - ago[key] if key in ago else None for key in MARKS}

    def row(self, data, event="activity_stuck"):
        done = emit_batch(self.paths.root, [fleet_event_request(
            event, fleet="test-fleet", subject_kind="actor", subject="bot:test-fleet/alice",
            source="pulse", data=data)])
        assert all(one.status == "committed" for one in done), done

    def updating(self, phase="quiesce", **marker):
        request = str(uuid4())
        planned_restart.write_marker(self.folder, request_id=request, reason="update", **marker)
        record = {"request_id": request, "phase": phase}
        (self.paths.root / "state").mkdir(exist_ok=True)
        (self.paths.root / "state/update.json").write_text(json.dumps(record, separators=(",", ":")))

    def alice(self, *, up=True, only=None, unit=True, tmux=None):
        """alice's status, her row in --json, and the table of the team. ``tmux`` answers the real look."""
        real = subprocess.run
        look = {"return_value": {"alice", "bob"} if up else {"bob"}} if tmux is None else {
            "side_effect": _check_tmux_sessions}
        with (patch("claudlobby.status.platform.system", return_value="Linux"),
              patch("claudlobby.status.unit_installed", return_value=unit),
              patch("claudlobby.status._check_tmux_sessions", **look),
              patch("claudlobby.status.subprocess.run", side_effect=lambda command, **kwargs: (
                  tmux(command) if tmux and command[0] == "tmux" else real(command, **kwargs))),
              patch("claudlobby.status._check_systemd_service",
                    side_effect=lambda bot, label: (up or bot == "bob", "exited" if up else "dead"))):
            found = collect_fleet_status(self.fleet, self.paths, only=only)
        rows = json.loads(format_json(found, "test-fleet"))["bots"]
        one = next(bs for bs in found if bs.name == "alice")
        return one, next(row for row in rows if row["name"] == "alice"), format_table(found, "test-fleet")


@pytest.fixture
def team(mock_fleet, mock_paths):  # noqa: F811
    _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["BUSY"])
    return Team(mock_fleet, mock_paths)


# --- down for an update ---------------------------------------------------------------


def test_a_bot_an_update_took_down_is_restarting_not_down(team):
    team.mark(".turn-open", MIN)
    assert team.alice(up=False)[1]["state"] == "down"
    team.updating(now=team.now - 5 * MIN)
    assert team.alice()[1]["restarting_since"] is None, "its session is there"
    bot, row, table = team.alice(up=False)
    assert (row["state"], row["turn"]) == ("restarting", None), "it was stopped on purpose, whatever it did"
    assert row["restarting_since"] == _iso(team.now - 5 * MIN)
    line = next(line for line in table.splitlines() if " alice " in line)
    assert line.split()[:3] == ["-", "alice", "restarting"], "no fault, so not the sign of one"
    assert "1/2 up" in table and "1 restarting for an update" in table
    assert f"since {_iso(team.now - 5 * MIN)}" in format_bot_detail(bot)
    assert "back on its own" in format_bot_detail(bot)


def test_restarting_ends_with_the_session_back_or_the_update_over(team):
    team.updating()
    assert team.alice()[1]["state"] == "working", "its session is up: it is back, or not stopped yet"
    team.updating(phase="done")
    assert team.alice(up=False)[1]["state"] == "down", "the update is over and it is not back"
    team.updating(now=team.now - planned_restart.MAX_AGE_S - MIN)
    assert team.alice(up=False)[1]["state"] == "down", "no update takes that long"


def test_a_note_to_leave_the_bot_alone_is_shown_while_it_stands(team):
    assert team.alice()[1]["left_alone"] is None
    note = leave_alone.leave(team.folder, by="operator", reason="a look", seconds=HOUR)
    _bot, row, table = team.alice(up=False)
    assert (row["left_alone"]["until"], row["left_alone"]["reason"]) == (note.end, "a look")
    assert f"alice: left alone until {note.end} (set by operator): a look. Its session is gone" in table
    leave_alone.end(team.folder, by="operator")
    assert team.alice()[1]["left_alone"] is None


def test_a_bot_stopped_on_purpose_stays_stopped_in_an_update(team):
    team.mark(".stopped", HOUR, json.dumps({
        "by": "bot:test-fleet/bob", "reason": "parked", "request_id": "r-1",
        "stopped_at": _iso(team.now - HOUR), "stopped_epoch": team.now - HOUR}, sort_keys=True) + "\n")
    team.updating()
    assert team.alice(up=False, unit=False)[1]["state"] == "stopped"


# --- a turn that needs a look ---------------------------------------------------------


def test_a_turn_the_pulse_calls_stuck_is_quiet_since_its_last_mark(team):
    data = team.marks(last_tool_call_epoch=3 * HOUR, last_no_turn_epoch=2 * HOUR, spawn_epoch=5 * HOUR)
    assert team.alice()[1]["turn"] is None, "past the limit, but the pulse has not said so"
    team.row(data)
    bot, row, table = team.alice()
    assert row["state"] == "working"
    assert row["turn"] == {"state": "quiet", "since": _iso(team.now - 2 * HOUR), "error": None}
    said = "in the middle of a turn, with no tool call for 2h"
    assert f"alice: {said}" in table and "1 quiet in the middle of a turn" in table
    assert next(line for line in table.splitlines() if " alice " in line).split()[0] == "!"
    assert said in format_bot_detail(bot)
    assert team.alice(only="alice")[1]["turn"] == row["turn"], "bot status reads the same"
    assert team.alice(up=False)[1]["turn"] is None, "no session, no turn to be quiet in"


@pytest.mark.parametrize("key", MARKS)
def test_the_pulses_verdict_ends_with_any_mark_it_was_judged_by(team, key):
    from claudlobby.turn_marks import quiet_since

    ago = dict(last_tool_call_epoch=3 * HOUR, last_no_turn_epoch=4 * HOUR, observed_since_epoch=9 * HOUR,
               spawn_epoch=8 * HOUR)
    data = team.marks(**ago)
    assert quiet_since(team.folder, data) == team.now - 3 * HOUR
    team.mark(MARKS[key], MIN)
    assert quiet_since(team.folder, data) is None
    team.marks(**ago)
    (team.folder / "data" / MARKS[key]).unlink()
    assert quiet_since(team.folder, data) is None


@pytest.mark.parametrize("ended, turn", [("Stop", None), ("StopFailure server_error", "failed")])
def test_a_verdict_does_not_outlive_the_turn_it_was_about(team, ended, turn):
    """A turn can end without another tool call, and keepalive may not have looked since."""
    data = team.marks(last_tool_call_epoch=3 * HOUR, last_no_turn_epoch=4 * HOUR, spawn_epoch=8 * HOUR)
    team.row(data)
    team.mark(".turn-open", 3 * HOUR)
    _land_heartbeats(team.paths.root, "test-fleet", "alice", ["IDLE"] * 3)
    assert team.alice()[1]["turn"]["state"] == "quiet"
    (team.folder / "data/.turn-open").unlink()
    team.mark(".turn-ended", HOUR, ended + "\n")
    said = team.alice()[1]["turn"]
    assert (said and said["state"]) == turn


def test_only_the_newest_verdict_counts(team):
    old = team.marks(last_tool_call_epoch=3 * HOUR)
    team.row(old)
    team.row(old | {"last_tool_call_epoch": team.now - HOUR})
    assert team.alice()[1]["turn"] is None


def test_a_turn_that_ended_on_an_error_is_named_until_something_follows_it(team):
    team.mark(".turn-ended", 40 * MIN, "StopFailure server_error\n")
    assert team.alice()[1]["turn"] is None, "its window shows a running turn"
    _land_heartbeats(team.paths.root, "test-fleet", "alice", ["IDLE"] * 3)
    bot, row, table = team.alice()
    assert (row["state"], row["turn"]) == (
        "idle", {"state": "failed", "since": _iso(team.now - 40 * MIN), "error": "server_error"})
    said = "its last turn ended on an error (server_error) 40m ago, and nothing has come after it"
    assert f"alice: {said}" in table and said in format_bot_detail(bot)
    team.mark(".turn-ended", 0, "StopFailure server_error\n")
    assert team.alice()[1]["turn"] is None, "nobody has looked at its window since"
    team.mark(".turn-ended", 40 * MIN, "StopFailure server_error\n")
    team.mark(".turn-input", MIN)
    assert team.alice()[1]["turn"] is None


def test_a_session_that_went_down_in_a_turn_says_so(team):
    team.mark(".turn-ended", HOUR, "Stop\n")
    assert team.alice(up=False)[1]["turn"] is None, "it was between two turns"
    team.mark(".turn-open", HOUR)
    bot, row, table = team.alice(up=False)
    assert (row["state"], row["turn"]) == ("down", {"state": "cut_off", "since": None, "error": None})
    said = "its session ended in the middle of a turn"
    assert f"alice: {said}" in table and said in format_bot_detail(bot)


def slow(command):
    raise subprocess.TimeoutExpired(command, 5)


def missing(command):
    raise FileNotFoundError(command[0])


def gone(command):
    return subprocess.CompletedProcess(command, 1)


@pytest.mark.parametrize("tmux", [slow, missing])
def test_a_look_that_got_no_answer_says_nothing_about_the_turn(team, tmux):
    """On a slow computer tmux may not answer in time, and the session of a busy bot is still there."""
    team.mark(".turn-open", HOUR)
    bot, row, table = team.alice(up=False, tmux=tmux)
    assert row["turn"] is None
    assert "middle of a turn" not in table + format_bot_detail(bot)
    assert team.alice(up=False, tmux=gone)[1]["turn"]["state"] == "cut_off", "tmux answered: no such session"


@pytest.mark.parametrize("tmux", [slow, missing])
def test_a_look_that_got_no_answer_is_unknown_and_not_down(team, tmux):
    bot, row, table = team.alice(tmux=tmux)
    assert (row["state"], row["session_undetermined"], row["tmux_alive"]) == ("unknown", True, False)
    line = next(line for line in table.splitlines() if " alice " in line)
    assert line.split()[:5] == ["?", "alice", "unknown", "up", "?"], "neither the sign nor the word of a dead bot"
    said = "its session did not answer, so whether it runs is not known"
    assert f"alice: {said}" in table and said in format_bot_detail(bot)
    assert "0/2 up, 2 undetermined" in table, "the bots missing from the count are not said to be down"
    assert team.alice(only="alice", tmux=tmux)[1]["state"] == "unknown", "bot status reads the same"
    team.updating()
    assert team.alice(tmux=tmux)[1]["state"] == "unknown", "nobody saw that it is down for the update"


def test_an_answer_that_there_is_no_session_stays_down(team):
    bot, row, table = team.alice(up=False, tmux=gone)
    assert (row["state"], row["session_undetermined"]) == ("down", False)
    assert next(line for line in table.splitlines() if " alice " in line).split()[0] == "x"
    assert "did not answer" not in table + format_bot_detail(bot)


# --- the pulse's own row ---------------------------------------------------------------


@needs_tmux
def test_the_row_of_a_real_sweep_is_the_verdict_status_reads(tmp_path, *, scratch_plane_env):
    from claudlobby.status import _pulse_verdicts
    from claudlobby.turn_marks import quiet_since

    fleet = Fleet(tmp_path)
    try:
        now = int(time.time())
        for name, quiet in (("hung", 45 * MIN), ("busy", 5 * MIN)):
            fleet.bot(name)
            for mark, ago in ((".last-tool-call", quiet), (".observed", 0), (".observed-since", 9 * HOUR)):
                _age(fleet.data(name, mark), now, ago)
        fleet.sweep(scratch_plane_env)
        assert _await(fleet.root, "SELECT COUNT(*) FROM events WHERE event = 'activity_stuck'", 1) == 1
        plane, why = plane_session(_paths(fleet.root), F)
        assert plane is not None, why
        try:
            verdicts = _pulse_verdicts(plane)
        finally:
            plane.close()
        assert set(verdicts) == {"hung"}
        assert quiet_since(fleet.bots / "hung", verdicts["hung"]) == now - 45 * MIN
    finally:
        fleet.close()


def _paths(root):
    from claudlobby.paths import Paths
    from tests.package_fixtures import source_package

    return Paths(root=root, fleet_dir=root / "local" / F, package=source_package())
