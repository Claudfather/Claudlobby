"""BOTS, the part of a manager's brief that says how each bot of the team stands (#1361, #2206).

Three things used to look alike from the outside: a bot at work, one quiet for hours with open work, and one
quiet for hours with nothing to do. The brief now has one line for each bot, those that need a person first.
It takes every fact from ``collect_fleet_status``, so it can't say anything else than `fleet status` does.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import claudlobby.status as status_mod
from claudlobby import leave_alone, stop_request, task_state
from claudlobby.brief import TEXT_ROW_LIMIT, build_brief, format_boot_brief, format_brief
from claudlobby.config import BotConfig, FleetConfig
from claudlobby.first_use import FirstUse
from claudlobby.plane.emit_api import emit_batch
from claudlobby.status import BotStatus, OpenAssignment, collect_fleet_status, format_json, format_table
from tests.plane_fixtures import _live_dispatch
from tests.test_activity_stuck_no_turn import _age
from tests.test_status import _land_heartbeats, mock_fleet, mock_paths, no_color  # noqa: F401

NOW = datetime(2026, 5, 4, 12, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
HOUR = 60 * MIN


def _z(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _bot(name, state, *titles, tokens=40_000, **facts):
    """One bot as `fleet status` found it, with an open assignment for each title."""
    work = tuple(OpenAssignment(f"wi_{name}{n}", f"asg_{name}{n}", title, "blocked" if state == "blocked" else "active")
                 for n, title in enumerate(titles))
    return BotStatus(**{
        "name": name, "state": state, "tmux_alive": state not in {"down", "stopped", "restarting"},
        "last_heartbeat": NOW - MIN, "open_assignments": len(work), "work_assignments": work,
        "context": {"tokens": tokens, "reason": None if tokens else "no_transcript"}, **facts})


def _team(*bots, viewer="lead"):
    from claudlobby.brief_bots import bot_rows

    rows = bot_rows(list(bots), viewer, NOW)
    return rows, _lines({"observed_at": _z(NOW), "items": rows})


def _lines(team, limit=TEXT_ROW_LIMIT):
    from claudlobby.brief_bots import bot_lines

    return bot_lines(team, limit)


def _turn(state, ago=None, error=None):
    return {"state": state, "since": _z(NOW - ago) if ago else None, "error": error}


# --- one line for each bot, those that need a person first -----------------------------


def test_the_section_reads_as_a_manager_needs_it():
    rows, lines = _team(
        _bot("lead", "working", "Plan the release", tokens=240_000, busy_age_secs=12 * 60),
        _bot("engineer", "idle", "Fix the export", tokens=310_000, idle_since=NOW - 5 * HOUR - 2 * MIN),
        _bot("writer", "blocked", "Write the help page", tokens=95_000, idle_since=NOW - 40 * MIN),
        _bot("reviewer", "down", "Review the login page", "Review the menu", tokens=182_000,
             last_heartbeat=NOW - 3 * HOUR - 10 * MIN, turn=_turn("cut_off")))
    assert lines == [
        "BOTS (4): 1 down, 1 waiting, 1 idle with open work, 1 working",
        "  reviewer  down, last seen 3h10m ago in the middle of a turn; 2 open: Review the login page; context 182k",
        "  writer    waiting 40m, its task is blocked; 1 open: Write the help page; context 95k",
        "  engineer  idle 5h02m with open work; 1 open: Fix the export; context 310k",
        "  lead      working 12m; 1 open: Plan the release; context 240k"]
    assert rows[2] == {
        "bot": "engineer", "group": "idle_with_work", "state": "idle", "pane_state": None, "turn": None,
        "since": _z(NOW - 5 * HOUR - 2 * MIN), "seconds": 18120, "open": 1,
        "task": {"task_id": "wi_engineer0", "title": "Fix the export"}, "context_tokens": 310_000,
        "stopping": None, "stopping_since": None, "stopping_by": None, "stopping_now": None,
        "stopping_waits_for": None, "stopping_waits_on": None, "stopping_looked_at": None,
        "stopping_nobody_looks": None, "stopping_begun": None, "left_alone": None, "menu": None, "screen_read_at": None,
        "unreadable": {}}


#: What one bot is, the group it stands in and what its line says. In the order of the section.
SAID = [
    (_bot("a", "down", last_heartbeat=NOW - HOUR), "needs_a_person", "down, last seen 1h00m ago; nothing open"),
    (_bot("b", "down", last_heartbeat=None), "needs_a_person", "down, no heartbeat on record; nothing open"),
    (_bot("s", "unknown", tmux_alive=False, turn=_turn("cut_off")), "needs_a_person",
     "unknown, its session is gone and nobody can tell whether it was stopped on purpose, in the middle of a turn; "
     "nothing open"),
    (_bot("c", "signed_out", signed_out_since=_z(NOW - 9 * MIN), turn=_turn("failed", 9 * MIN, "authentication")),
     "needs_a_person", "signed out of Claude for 9m; nothing open"),
    (_bot("d", "first_use", first_use=FirstUse("trust-folder")), "needs_a_person",
     "at one of Claude's first-use screens; nothing open"),
    (_bot("e", "working", "Sort the inbox", turn=_turn("quiet", 130 * MIN), busy_age_secs=9000), "needs_a_person",
     "in the middle of a turn, no tool call for 2h10m; 1 open: Sort the inbox"),
    (_bot("f", "idle", turn=_turn("failed", 40 * MIN, "server_error"), idle_since=NOW - 40 * MIN), "needs_a_person",
     "its last turn ended on an error (server_error) 40m ago; nothing open"),
    (_bot("g", "stale", last_heartbeat=NOW - 25 * MIN), "unknown", "unknown, no heartbeat for 25m; nothing open"),
    (_bot("h", "unknown", last_heartbeat=None), "unknown", "unknown, no heartbeat on record; nothing open"),
    (_bot("i", "unknown", pane_state="UNKNOWN"), "unknown",
     "unknown, its heartbeat could not tell what it does; nothing open"),
    (_bot("j", "unknown", tmux_alive=False), "unknown",
     "unknown, its session is gone and nobody can tell whether it was stopped on purpose; nothing open"),
    (_bot("k", "blocked", "One", "Two", idle_since=NOW - 2 * HOUR), "waiting",
     "waiting 2h00m, its tasks are blocked; 2 open: One"),
    (_bot("l", "unknown", "One", pane_state="HELD"), "waiting",
     "waiting, a text in its input box was never sent; 1 open: One"),
    (_bot("m", "unknown", "One", pane_state="LIMIT"), "waiting", "waiting, its usage limit is reached; 1 open: One"),
    (_bot("n", "idle", "One", idle_since=None), "idle_with_work",
     "idle with open work, since when is unknown; 1 open: One"),
    (_bot("o", "idle", idle_since=NOW - 5 * HOUR), "idle", "idle 5h00m, nothing open"),
    (_bot("p", "working", busy_age_secs=None), "working", "working; nothing open"),
    (_bot("q", "restarting", restarting_since="2026-05-04T09:12:44Z"), "away",
     "restarting for an update since 09:12 UTC; nothing open"),
    (_bot("r", "stopped", "One", stopped_since=_z(NOW - 53 * HOUR), last_heartbeat=NOW - 54 * HOUR), "away",
     "stopped on purpose 2d5h ago; 1 open: One"),
]


@pytest.mark.parametrize("bot, group, said", SAID, ids=[one[2].split(";")[0][:40] for one in SAID])
def test_each_state_has_a_group_and_words_of_its_own(bot, group, said):
    (row,), lines = _team(bot)
    assert (row["group"], row["state"]) == (group, bot.state)
    assert lines[1] == f"  {bot.name}  {said}; context 40k"


def test_those_that_need_a_person_come_first_and_the_manager_last_in_its_group():
    given = [bot for bot, _group, _said in SAID]
    rows, lines = _team(*reversed(given), viewer="c")
    order = [row["bot"] for row in rows]
    groups = list(dict.fromkeys(group for _bot, group, _said in SAID))
    assert [row["group"] for row in rows] == sorted((row["group"] for row in rows), key=groups.index)
    assert order[:7] == ["f", "e", "d", "s", "b", "a", "c"], "in the team's own order, and the manager's line last"
    assert order[7:11] == ["j", "i", "h", "g"]
    assert lines[0] == (
        "BOTS (19): 1 after a failed turn, 1 quiet in the middle of a turn, 1 at Claude's first-use screens, "
        "5 unknown, 2 down, 1 signed out of Claude, 3 waiting, 1 idle with open work, 1 idle, 1 working, "
        "1 stopped on purpose, 1 restarting for an update")


def test_no_count_shows_the_inner_name_of_a_group():
    turns = (None, _turn("quiet", HOUR), _turn("failed", HOUR, "server_error"), _turn("cut_off"))
    for state in ("working", "idle", "blocked", "stale", "unknown", "down", "signed_out", "first_use", "stopped",
                  "restarting"):
        for turn in turns:
            for titles in ((), ("One",)):
                (_row,), lines = _team(_bot("ada", state, *titles, turn=turn))
                assert lines[0].startswith("BOTS (1): 1 ") and "_" not in lines[0], (state, turn, lines[0])


def test_a_big_team_is_cut_in_the_text_and_says_so():
    team = {"items": _team(*(_bot(f"bot{n:02}", "idle", idle_since=NOW - HOUR) for n in range(12)),
                          _bot("last", "down"))[0]}
    lines = _lines(team)
    assert len(team["items"]) == 13 and len(lines) == TEXT_ROW_LIMIT + 2
    assert lines[0] == "BOTS (13): 1 down, 12 idle", "the first line counts every bot"
    assert lines[1].startswith("  last   down"), "the one that needs a person is never cut before another"
    assert lines[-1] == "    ... showing 10 of 13, those that need a person first — full list in --json"


# --- what could not be read ------------------------------------------------------------


def test_what_could_not_be_read_is_a_word_of_its_own_and_never_reads_as_fine():
    rows, lines = _team(
        _bot("ada", "unknown", "One", session_undetermined=True, tmux_alive=False),
        _bot("ben", "idle", tokens=None, idle_since=NOW - HOUR, open_assignments=None, work_assignments=(),
             work_unavailable="the Task snapshot could not answer: locked"),
        _bot("cleo", "working", busy_age_secs=60, open_assignments=None, work_assignments=(), current_task=None,
             work_unavailable="no actor identity for bot:t/cleo"))
    assert lines == [
        "BOTS (3): 2 unknown, 1 working",
        "  ada   unknown, its session did not answer; 1 open: One; context 40k",
        "  ben   idle 1h00m; open work unknown (the Task snapshot could not answer: locked); "
        "context unknown (no_transcript)",
        "  cleo  working 1m; open work unknown (no actor identity for bot:t/cleo); context 40k"]
    ada, ben, cleo = rows
    assert [row["unreadable"] for row in rows] == [
        {"state": "its session did not answer"},
        {"open": "the Task snapshot could not answer: locked", "context_tokens": "no_transcript"},
        {"open": "no actor identity for bot:t/cleo"}]
    assert (ben["open"], ben["task"], ben["context_tokens"]) == (None, None, None), "never a zero"
    assert "nothing open" not in "".join(lines)


def test_without_the_plane_a_bot_is_unknown_whether_its_session_is_there_or_not():
    gone = "restore the file"
    rows, lines = _team(*(
        _bot(name, "unknown", tmux_alive=up, plane_unreachable=gone, work_unavailable=gone, last_heartbeat=None,
             open_assignments=None, work_assignments=()) for name, up in (("ada", True), ("ben", False))))
    why = "the plane could not be read"
    assert lines[1:] == [f"  ada  unknown, {why}; open work unknown ({why}); context 40k",
                         f"  ben  unknown, its session is gone and {why}; open work unknown ({why}); context 40k"]
    (row,), lines = _team(_bot("ben", "unknown", tmux_alive=False, plane_unreachable=gone, turn=_turn("cut_off")))
    assert row["group"] == "needs_a_person"
    assert lines == ["BOTS (1): 1 unknown", f"  ben  unknown, its session is gone and {why}, in the middle of a turn; "
                     "nothing open; context 40k"]


# --- the brief itself, on a throwaway plane --------------------------------------------


class Computer:
    """A team whose sessions, services and plane answer as told; every read of the brief is the real one."""

    def __init__(self, fleet, paths):
        self.fleet, self.paths, self.up, self.tmux = fleet, paths, {"alice", "bob"}, None
        self.now = int(time.time())
        self.data = paths.bot_runtime("alice") / "data"
        self.data.mkdir(parents=True)

    def _run(self, command, **kwargs):
        if command[0] != "tmux":
            return REAL_RUN(command, **kwargs)
        if self.tmux:
            raise self.tmux
        return subprocess.CompletedProcess(command, 0 if command[command.index("-t") + 1] in self.up else 1, "")

    def look(self, read):
        with (patch("claudlobby.status.platform.system", return_value="Linux"),
              patch("claudlobby.status.unit_installed", return_value=True),
              patch("claudlobby.status.subprocess.run", side_effect=self._run),
              patch("claudlobby.status._check_systemd_service", return_value=(True, "exited"))):
            return read()

    def brief(self, viewer="bob", bots=True):
        return self.look(lambda: build_brief(self.fleet, self.paths, viewer, self.now, bots=bots))

    def rows(self, brief):
        return {row["bot"]: row for row in brief["bots"]["items"]}


REAL_RUN = subprocess.run


@pytest.fixture
def computer(mock_fleet, mock_paths, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CLAUDLOBBY_FLEET", "test-fleet")
    _land_heartbeats(mock_paths.root, "test-fleet", "alice", ["IDLE"] * 6)
    _land_heartbeats(mock_paths.root, "test-fleet", "bob", ["BUSY"] * 3)
    out = emit_batch(mock_paths.root, [
        {"event_type": "system", "emitter": "t", "fleet": "test-fleet", "source_ref": f"fleet-events:seen:{bot}",
         "occurred_at": _z(datetime.now(timezone.utc)),
         "payload": {"event": "checkin_skipped", "subject_kind": "actor", "subject": f"bot:test-fleet/{bot}",
                     "data": {"source": "t", "data": {"bot": bot}}}} for bot in ("alice", "bob")])
    assert [one.status for one in out] == ["committed"] * 2, "the plane knows both bots"
    return Computer(mock_fleet, mock_paths)


def _named(brief):
    return {one["field"]: one["reason"] for one in brief["degraded"] if one["field"].startswith("bots")}


def test_the_managers_brief_says_what_fleet_status_says(computer):
    task_id, _assignment, _message = _live_dispatch(
        computer.paths.root, "1", "t-1", ts=_z(datetime.now(timezone.utc)), bot="alice", fleet="test-fleet",
        title="Fix the export")
    found = {bs.name: bs for bs in computer.look(lambda: collect_fleet_status(computer.fleet, computer.paths))}
    brief = computer.brief()
    rows = computer.rows(brief)
    assert [row["bot"] for row in brief["bots"]["items"]] == ["alice", "bob"]
    assert [row["group"] for row in brief["bots"]["items"]] == ["idle_with_work", "working"]
    for name, bs in found.items():
        assert (rows[name]["state"], rows[name]["turn"], rows[name]["open"]) == (bs.state, bs.turn, bs.open_assignments)
        assert rows[name]["context_tokens"] == bs.context["tokens"]
    assert rows["alice"]["since"] == _z(found["alice"].idle_since)
    assert rows["alice"]["task"] == {"task_id": task_id, "title": "Fix the export"}
    text = format_brief(brief)
    assert "\nBOTS (2): 1 idle with open work, 1 working\n" in text
    assert "  alice  idle 6m with open work; 1 open: Fix the export; context unknown (" in text
    assert text.index("\nBOTS") < text.index("\nWORK"), "who needs a person comes before the list of tasks"
    json.dumps(brief)


def test_a_bot_that_went_down_in_a_turn_comes_first(computer):
    _age(computer.data / ".turn-open", computer.now, 3600)
    computer.up = {"bob"}
    row = computer.brief()["bots"]["items"][0]
    assert (row["bot"], row["group"], row["state"], row["turn"]["state"]) == (
        "alice", "needs_a_person", "down", "cut_off")


# --- a stop on record: `fleet status` says it, so does the brief ------------------------


def _stop(computer, mode="after_step", *, waits_for="step"):
    """A stop asked for alice that the every-minute job looks at, as `bot stop` records it. One that waits for
    nothing any more has begun."""
    (computer.data.parent / "bot.conf").write_text("BOT_SERVICE=com.test.alice\n")
    (computer.paths.root / "state").mkdir(exist_ok=True)
    stop_request.ask(computer.paths.root, "com.test.alice", request_id="1", fleet="test-fleet", bot="alice",
                     mode=mode, by="operator", team=waits_for == "team")
    if waits_for is None:
        stop_request.begin(computer.paths.root, "com.test.alice", request_id="1", mode=mode)
    else:
        stop_request.looked(computer.paths.root, "com.test.alice", request_id="1", waits_for=waits_for)
    (computer.data / ".observed").touch()


def _alice(computer):
    """Her row, the first line of the section and her own, and what `fleet status --json` has of the stop."""
    brief = computer.brief()
    found = computer.look(lambda: collect_fleet_status(computer.fleet, computer.paths))
    said, = (bot for bot in json.loads(format_json(found, "test-fleet"))["bots"] if bot["name"] == "alice")
    row, lines = computer.rows(brief)["alice"], format_brief(brief).splitlines()
    assert {key: row[key] for key in row if key.startswith("stopping")} == {
        key: said[key] for key in said if key.startswith("stopping")}, "the same fields, with the same values"
    first = next(n for n, line in enumerate(lines) if line.startswith("BOTS ("))
    return row, lines[first], next(line for line in lines[first:] if line.startswith("  alice "))


@pytest.mark.parametrize("mode, waits_for, said", [
    ("after_step", "step", "stopping after this step"), ("now", "failed_try", "stopping as soon as it can"),
    ("after_step", "team", "stopping after its team"), ("after_step", None, "being stopped now")])
def test_a_bot_that_is_to_stop_says_so_and_keeps_its_place(computer, mode, waits_for, said):
    _stop(computer, mode, waits_for=waits_for)
    row, first, line = _alice(computer)
    assert (row["group"], row["stopping"], row["stopping_nobody_looks"]) == ("idle", "waiting", False)
    assert row["stopping_begun"] is (waits_for is None)
    assert first == "BOTS (2): 1 idle, 1 working"
    assert line.startswith(f"  alice  idle 6m, nothing open; {said}; context ")


def test_a_stop_that_nothing_is_finishing_needs_a_person(computer):
    _stop(computer)
    _age(computer.data / ".observed", computer.now, 3600)
    row, first, line = _alice(computer)
    assert (row["group"], row["stopping"], row["stopping_nobody_looks"]) == ("needs_a_person", "waiting", True)
    assert first == "BOTS (2): 1 with a stop that nothing is finishing, 1 working"
    assert line.startswith("  alice  idle 6m; stopping after this step, but nothing on this computer is finishing "
                           "this stop; nothing open; context ")


def test_a_stop_that_cannot_be_read_needs_a_person(computer):
    _stop(computer)
    stop_request.request_path(computer.paths.root, "com.test.alice").write_text("{")
    row, first, line = _alice(computer)
    assert (row["group"], row["stopping"], row["stopping_nobody_looks"]) == ("needs_a_person", "unreadable", None)
    assert first == "BOTS (2): 1 with a stop that can't be read, 1 working"
    assert line.startswith("  alice  idle 6m; a stop is on record but can't be read, and new messages to it are "
                           "refused; nothing open; context ")
    computer.up = {"bob"}
    row, first, line = _alice(computer)
    assert (row["group"], first) == ("needs_a_person", "BOTS (2): 1 down, 1 working")
    assert line.startswith("  alice  down, last seen ") and "; a stop is on record but can't be read" in line


# --- a bot with a note to leave it alone (#4075) ----------------------------------------


def _note(end, by="operator", reason="I compare two ways to do this"):
    return leave_alone.Note(until=int(end.timestamp()), by=by, reason=reason, set_at=int(NOW.timestamp()))


def test_a_note_to_leave_a_bot_alone_stands_in_its_line_and_moves_nobody():
    rows, lines = _team(
        _bot("lead", "working", busy_age_secs=60),
        _bot("alex", "idle", "Fix the export", idle_since=NOW - 40 * MIN, left_alone=_note(NOW + 6 * HOUR)),
        _bot("bo", "down", last_heartbeat=NOW - 2 * HOUR, left_alone=_note(NOW + HOUR, "bot:acme/lead", "A look.")),
        _bot("kit", "idle", idle_since=NOW - 5 * MIN, left_alone=leave_alone.Note(int((NOW + HOUR).timestamp()))))
    assert lines == [
        "BOTS (4): 1 down, 1 idle with open work, 1 idle, 1 working; left alone: bo, alex, kit",
        "  bo    down, last seen 2h00m ago; left alone until 2026-05-04T13:00:00Z (set by bot:acme/lead): A look. Its "
        "session is gone, and keepalive does not bring it back before then; nothing open; context 40k",
        "  alex  idle 40m with open work; left alone until 2026-05-04T18:00:00Z (set by operator): I compare two ways "
        "to do this; 1 open: Fix the export; context 40k",
        "  kit   idle 5m, nothing open; a note to leave it alone is on record but can't be read; it counts until "
        "2026-05-04T13:00:00Z; context 40k",
        "  lead  working 1m; nothing open; context 40k"]
    assert rows[1]["left_alone"] == {"state": "set", "until": "2026-05-04T18:00:00Z", "by": "operator",
                                     "reason": "I compare two ways to do this", "set_at": _z(NOW)}
    assert rows[2]["left_alone"] == {"state": "unreadable", "until": "2026-05-04T13:00:00Z", "by": None,
                                     "reason": None, "set_at": None}


def test_a_bot_whose_line_is_cut_is_still_named_as_left_alone():
    crew = [_bot(f"b{n:02}", "idle", idle_since=NOW) for n in range(TEXT_ROW_LIMIT + 2)]
    crew[-1].left_alone = _note(NOW + HOUR)
    first, *shown = _team(*crew)[1]
    assert first == f"BOTS ({TEXT_ROW_LIMIT + 2}): {TEXT_ROW_LIMIT + 2} idle; left alone: {crew[-1].name}"
    assert not any(line.startswith(f"  {crew[-1].name} ") for line in shown)


def test_the_brief_and_fleet_status_say_the_same_of_a_note(computer):
    note = leave_alone.leave(computer.data.parent, by="operator", reason="a look " * 20, seconds=3600)
    brief = computer.brief()
    found = computer.look(lambda: collect_fleet_status(computer.fleet, computer.paths))
    said, = (bot for bot in json.loads(format_json(found, "test-fleet"))["bots"] if bot["name"] == "alice")
    assert computer.rows(brief)["alice"]["left_alone"] == said["left_alone"] != None  # noqa: E711
    words = note.line("alice")
    assert f"; {words}; " in format_brief(brief)
    assert f"  alice: {words}\n" in format_table(found, "test-fleet")


def _at_start(computer, viewer="bob"):
    from claudlobby.brief_bots import left_alone_at_start

    return left_alone_at_start(computer.fleet, computer.paths, viewer, computer.now)


def test_the_short_brief_at_a_start_names_them_for_the_manager(computer, monkeypatch):
    assert _at_start(computer) is None
    computer.now = int(NOW.timestamp())
    monkeypatch.setattr(leave_alone.time, "time", lambda: computer.now)
    leave_alone.leave(computer.data.parent, by="operator", reason="a look", seconds=6 * 3600)
    assert _at_start(computer) == "left alone: alice until 18:00 UTC"
    assert _at_start(computer, "alice") is None, "a worker is told of nobody"
    leave_alone.leave(computer.data.parent, by="operator", reason="a look", seconds=12 * 3600)
    assert _at_start(computer) == "left alone: alice until 2026-05-05 00:00 UTC", "the end is not today"
    (computer.data / ".leave-alone").write_text("half a li")
    assert _at_start(computer).startswith("left alone: alice until ")
    assert _at_start(computer).endswith(" UTC (its note can't be read)")
    leave_alone.end(computer.data.parent, by="operator")
    assert _at_start(computer) is None


def test_the_short_brief_at_a_start_names_three_and_counts_the_others(computer):
    names = ["ann", "ben", "cat", "dan", "eve"]
    computer.fleet.bots.update({name: BotConfig(bot_id=name, name=name, expertise=["eng"]) for name in names})
    for name in names:
        (computer.paths.bot_runtime(name) / "data").mkdir(parents=True)
        leave_alone.leave(computer.paths.bot_runtime(name), by="operator", reason="a look", seconds=60)
    said = _at_start(computer)
    assert [name for name in names if f"{name} until " in said] == names[:3] and said.endswith(", +2 more")


def test_the_line_at_a_start_stands_under_the_header_and_changes_nothing_else(computer):
    brief = computer.brief(bots=False)
    boot = format_boot_brief(brief, {}, left_alone="left alone: alice until 18:00 UTC").splitlines()
    assert boot[1] == "left alone: alice until 18:00 UTC"
    assert boot[:1] + boot[2:] == format_boot_brief(brief, {}).splitlines()


def test_only_the_full_brief_of_a_manager_has_the_section(computer):
    worker = computer.brief("alice")
    assert "bots" not in worker and not _named(worker) and "BOTS" not in format_brief(worker)
    assert worker == computer.brief("alice", bots=False), "a worker's brief is the one it was"
    with patch.object(status_mod, "collect_fleet_status", side_effect=AssertionError("nobody asked")):
        assert "bots" not in computer.brief(bots=False) and "bots" not in computer.brief("alice")


def test_a_manager_alone_has_no_team_to_look_after(computer):
    alone = FleetConfig(name="test-fleet", manager="bob", service_prefix="com.test",
                        bots={"bob": BotConfig(bot_id="bob", name="bob", expertise=["eng"])})
    computer.fleet = alone
    with patch.object(status_mod, "collect_fleet_status", side_effect=AssertionError("nobody asked")):
        brief = computer.brief()
    assert "bots" not in brief and "BOTS" not in format_brief(brief)


def test_the_tasks_are_read_once_for_the_whole_brief(computer):
    reads, real = [], task_state.read_tasks

    def counted(conn, **kwargs):
        reads.append(kwargs)
        return real(conn, **kwargs)

    with (patch.object(task_state, "read_tasks", counted), patch("claudlobby.task_work_queries.read_tasks", counted)):
        assert computer.rows(computer.brief())["alice"]["open"] == 0
    assert len(reads) == 1, reads


def test_a_session_that_did_not_answer_is_named(computer):
    computer.tmux = subprocess.TimeoutExpired("tmux", 5)
    brief = computer.brief()
    assert {row["state"] for row in brief["bots"]["items"]} == {"unknown"}
    assert _named(brief)["bots.session"] == "its session did not answer: alice, bob"
    assert "BOTS (2): 2 unknown  [degraded: #1361]" in format_brief(brief)


def test_tasks_that_cannot_be_read_are_named(computer):
    with patch("claudlobby.status.read_fleet_work", side_effect=RuntimeError("no such table")):
        brief = computer.brief()
    assert computer.rows(brief)["alice"]["open"] is None and computer.rows(brief)["alice"]["state"] == "idle"
    assert "no such table" in _named(brief)["bots.work"] and "alice, bob" in _named(brief)["bots.work"]


def test_a_transcript_that_cannot_be_read_is_named_and_a_missing_one_is_not(computer):
    assert not _named(computer.brief()), "a bot that never ran has no transcript, which is no fault"
    with patch("claudlobby.transcript_usage.current_context", side_effect=PermissionError("no")):
        brief = computer.brief()
    assert _named(brief) == {"bots.context": "context_read_failed: PermissionError: alice, bob"}


def test_heartbeats_that_cannot_be_read_are_named(computer):
    with patch("claudlobby.status._newest_heartbeat_rows", side_effect=RuntimeError("damaged")):
        brief = computer.brief()
    assert {row["state"] for row in brief["bots"]["items"]} == {"unknown"}
    assert "damaged" in _named(brief)["bots.heartbeats"]


def test_without_a_plane_the_section_still_says_whose_session_is_there(computer):
    (computer.paths.root / "state/plane/plane.db").unlink()
    computer.up = {"bob"}
    brief = computer.brief()
    text = format_brief(brief)
    assert "  alice  unknown, its session is gone and the plane could not be read; open work unknown (" in text
    assert "  bob    unknown, the plane could not be read; open work unknown (" in text
    assert "no plane db" in _named(brief)["bots.heartbeats"]


def test_a_failed_read_of_the_team_costs_only_the_section(computer):
    with patch.object(status_mod, "collect_fleet_status", side_effect=OSError("no more files")):
        brief = computer.brief()
    assert brief["bots"] == {}, "no empty list, which would read as a team without a bot"
    assert "no more files" in _named(brief)["bots"] and brief["work"]["items"] == []
    assert "\nBOTS  [degraded: #1361]\n  (unavailable — see DEGRADED)\n" in format_brief(brief)
