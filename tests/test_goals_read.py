"""What a team works toward: the goals somebody opened by name, on its task list and on one task."""
from dataclasses import replace
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks, workstream_operations as ws
from claudlobby.plane import goals_read, view
from claudlobby.report_payload import ReportPayload
from claudlobby.task_state import TaskStateError, read_moves, tasks_by_workstream, workstream_task_ids
from tests.test_task_operations import estate  # noqa: F401
from tests.test_workstream_backfill import _open
from tests.test_workstream_id_across_teams import _team


@pytest.fixture
def team(estate):  # noqa: F811
    ctx, conn = estate
    return Team(ctx, conn)


class Team:
    def __init__(self, ctx, conn):
        self.ctx, self.conn = ctx, conn

    def task(self, title, goal=None):
        return tasks.admit(self.ctx, str(uuid4()), title=title, workstream_id=goal).task_id

    def finish(self, task_id):
        given = tasks.assign(self.ctx, str(uuid4()), task_id, bot_id="worker").assignment_id
        worker = replace(self.ctx, caller=self.ctx.bots["worker"])
        tasks.accept(worker, str(uuid4()), given)
        tasks.complete(worker, str(uuid4()), given, ReportPayload("completed", summary="Done."))

    def drop(self, task_id):
        tasks.withdraw(self.ctx, str(uuid4()), task_id, reason="Not needed.")

    def close(self, goal, how="abandoned"):
        ws.apply(self.ctx, "close", {"id": goal, "status": how}, request_id=str(uuid4()))

    def list(self, fleet="example", **more):
        return view._fetch_tasks(self.conn, fleet, root=self.ctx.root, **more)

    def goals(self):
        return self.list()["goals"]

    def goal_of(self, task_id):
        return view._fetch_task_detail(self.conn, task_id, "example", root=self.ctx.root)["task"]["goal"]


def test_a_goal_tells_who_set_it_its_tasks_and_which_are_open(team):
    goal = _open(team.ctx, "Win back the tees page")
    written, photos, prices = (team.task(title, goal) for title in ("Write it", "New photos", "Check prices"))
    team.finish(written)
    team.drop(prices)
    assert team.goals() == [{"id": goal, "title": "Win back the tees page", "by_alias": "bot:example/manager",
                             "tasks": 3, "done": 1, "open_task_ids": [photos]}]
    assert team.list()["more_goals"] is False
    assert team.goal_of(photos) == {"id": goal, "title": "Win back the tees page"}


def test_a_tasks_own_workstream_is_never_a_goal(team):
    alone = team.task("Fix the footer")
    own = ws.task_workstream_id(alone)
    assert ws.TASK_WORKSTREAM_ID.fullmatch(own)
    matches = team.conn.execute("SELECT ? GLOB ?, ? GLOB ?, ? GLOB ?", (own, goals_read.OWN, "ws_shop", goals_read.OWN,
                                                                      "ws-" + own[3:], goals_read.OWN)).fetchone()
    assert tuple(matches) == (1, 0, 0)
    assert team.goals() == [] and team.goal_of(alone) is None


def test_a_goal_closes_with_its_last_open_task_and_its_tasks_still_tell_it(team):
    goal = _open(team.ctx, "A shop that feels instant")
    first, second = team.task("Measure", goal), team.task("Shrink the photos", goal)
    team.finish(first)
    assert [row["id"] for row in team.goals()] == [goal]
    team.finish(second)
    assert team.goals() == []
    assert team.goal_of(second) == {"id": goal, "title": "A shop that feels instant"}


def test_a_goal_without_a_task_stays_until_somebody_closes_it(team):
    goal = _open(team.ctx, "Reports people read")
    assert team.goals() == [{"id": goal, "title": "Reports people read", "by_alias": "bot:example/manager",
                             "tasks": 0, "done": 0, "open_task_ids": []}]
    team.close(goal)
    assert team.goals() == []


def test_a_moved_task_counts_where_it_went(team):
    here, there = _open(team.ctx, "Here"), _open(team.ctx, "There")
    stays, goes = team.task("Stays", here), team.task("Goes", here)
    tasks.move(team.ctx, str(uuid4()), goes, workstream_id=there, reason="It belongs there.")
    assert [(row["id"], row["open_task_ids"]) for row in team.goals()] == [(there, [goes]), (here, [stays])]
    assert team.goal_of(goes) == {"id": there, "title": "There"}


def test_the_goals_come_newest_first_with_the_first_page_of_one_team_only(team, monkeypatch):
    first, second = _open(team.ctx, "First"), _open(team.ctx, "Second")
    assert [row["id"] for row in team.goals()] == [second, first]
    assert "goals" not in team.list(fleet=None)
    assert "goals" not in view._fetch_task_summary(team.conn, "example", root=team.ctx.root)
    monkeypatch.setattr(view, "task_board_candidates", lambda conn, *, fleet_uid, cursor: ((), None))
    assert "goals" in team.list() and "goals" not in team.list(cursor="a-later-page")


def test_a_long_title_is_cut_and_a_long_list_says_that_there_are_more(team, monkeypatch):
    long = "Prices " + "and more " * 60
    for title in ("One", "Two"):
        _open(team.ctx, title)
    monkeypatch.setattr(goals_read, "SHOWN", 1)
    answer = team.list()
    assert [row["title"] for row in answer["goals"]] == ["Two"] and answer["more_goals"] is True
    monkeypatch.setattr(goals_read, "SHOWN", 20)
    monkeypatch.setattr(goals_read, "LOOKED", 1)
    assert team.list()["more_goals"] is True
    monkeypatch.setattr(goals_read, "LOOKED", 100)
    assert team.list()["more_goals"] is False
    ws.apply(team.ctx, "open", {"title": long, "id": "ws-long", "project": None, "owner": None, "next": None},
             request_id=str(uuid4()))
    shown = team.goals()[0]["title"]
    assert len(shown) <= goals_read.TITLE and shown.endswith("…") and long.startswith(shown[:-1])


def test_a_team_without_a_goal_costs_no_look_through_its_tasks(team, monkeypatch):
    team.task("Fix the footer")

    def looked(*_args, **_words):
        raise AssertionError("it looked through the tasks for goals")
    for name in ("read_moves", "read_tasks", "tasks_by_workstream"):
        monkeypatch.setattr(goals_read, name, looked)
    answer = team.list()
    assert (answer["goals"], answer["more_goals"], len(answer["tasks"])) == ([], False, 1)


def test_one_look_for_many_workstreams_answers_as_a_look_for_each(team):
    ctx, conn = team.ctx, team.conn
    other = _team(conn, ctx.root, ctx.host_uid, "beta")
    here, there, empty, emptied, ended = (_open(ctx, title) for title in ("Here", "There", "Empty", "Emptied", "Ended"))
    theirs = _open(other, "Theirs")
    tasks.admit(other, str(uuid4()), title="Not ours", workstream_id=theirs)
    stays, late, first, second, left, done = (team.task(title, goal) for title, goal in (
        ("Stays", here), ("Late", here), ("First", there), ("Second", there), ("Left", emptied), ("Done", ended)))
    team.finish(done)
    for task, goal in ((left, there), (late, there), (second, here), (late, here), (late, there)):
        tasks.move(ctx, str(uuid4()), task, workstream_id=goal, reason="It belongs there.")
    asked = (here, there, empty, emptied, ended, "ws-unknown", theirs, ws.task_workstream_id(first))
    together = tasks_by_workstream(conn, fleet_uid=ctx.fleet_uid, workstream_ids=asked)
    # Those admitted into it come first, in that order, then those that moves brought, the newest move last.
    assert together == {here: ((stays, second), True), there: ((first, left, late), True), empty: ((), False),
                        emptied: ((), True), ended: ((done,), False), "ws-unknown": ((), False), theirs: ((), False),
                        ws.task_workstream_id(first): ((), False)}
    moves = read_moves(conn, fleet_uid=ctx.fleet_uid)
    assert together == tasks_by_workstream(conn, fleet_uid=ctx.fleet_uid, workstream_ids=asked, moves=moves)
    for goal in asked:
        assert together[goal] == workstream_task_ids(conn, fleet_uid=ctx.fleet_uid, workstream_id=goal)
        closed = [tasks.workstream_closed(conn, fleet_uid=ctx.fleet_uid, workstream_id=goal, **more)
                  for more in ({}, {"moves": moves, "held": together[goal]})]
        assert closed == [{emptied: "closed: a move took its last task out of it",
                           ended: "closed: every task in it has ended"}.get(goal)] * 2, goal
    assert tasks_by_workstream(conn, fleet_uid=ctx.fleet_uid, workstream_ids=()) == {}


def test_goals_that_cannot_be_read_are_told_as_such_and_the_tasks_still_come(team, monkeypatch):
    goal = _open(team.ctx, "Win back the tees page")
    task = team.task("Write it", goal)

    def unreadable(*_args, **_words):
        raise TaskStateError("a row that isn't in the expected shape")
    monkeypatch.setattr(goals_read, "read_tasks", unreadable)
    answer = team.list()
    assert answer["goals"] is None and answer["more_goals"] is False
    assert [card["task_id"] for card in answer["tasks"]] == [task]


def test_the_rule_for_closed_is_the_one_that_refuses_a_join(team, monkeypatch):
    goal = _open(team.ctx, "Win back the tees page")
    team.task("Write it", goal)
    asked = []
    monkeypatch.setattr(tasks, "workstream_closed", lambda conn, **words: asked.append(words["workstream_id"]) or "closed")
    assert team.goals() == [] and asked == [goal]
