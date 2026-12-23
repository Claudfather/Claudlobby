"""``/api/waiting``: every request and question that waits for a person, whatever the task board shows."""

from dataclasses import replace
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from claudlobby import git_projects, task_operations as tasks, task_permissions as permissions
from claudlobby.plane import view
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.identity import resolve, resolve_party
from claudlobby.report_payload import ReportPayload
from tests.package_fixtures import source_package
from tests.test_task_operations import _manager_route, estate  # noqa: F401

DAY = "2026-12-12T00:00:00Z"
MERGE = git_projects.merge_scope("shop", "task/prices", "b" * 40)


class Team:
    """One team's lead and worker on the computer, and what they ask a person."""

    def __init__(self, ctx, conn):
        self.lead, self.conn = ctx, conn
        self.worker = replace(ctx, caller=ctx.bots["worker"])
        uid = resolve_party(conn, "human:owner", now=DAY, fleet_uid=ctx.fleet_uid)
        self.human = replace(ctx, caller=tasks.TaskActor(uid, "human:owner"), caller_fleet_uid=None)

    def beside(self, name):
        """A second team on the same computer, with bots of the same names."""
        fleet_uid = resolve(self.conn, "fleet", name, now=DAY)
        bots = {bot: tasks.TaskActor(resolve_party(self.conn, f"bot:{name}/{bot}", now=DAY, fleet_uid=fleet_uid),
                                     f"bot:{name}/{bot}") for bot in self.lead.bots}
        context = replace(self.lead.context, fleet=replace(self.lead.context.fleet, name=name))
        return Team(replace(self.lead, context=context, fleet_uid=fleet_uid, caller=bots["manager"], bots=bots), self.conn)

    def task(self, title):
        task = tasks.admit(self.lead, str(uuid4()), title=title)
        return tasks.assign(self.lead, str(uuid4()), task.task_id, bot_id="worker")

    def ask(self, task, scope=MERGE):
        return permissions.request_permission(self.worker, str(uuid4()), task.task_id, scope=scope, reason="It is ready.")

    def raise_(self, task, question="Is the shop open on Sundays?"):
        return tasks.escalate(self.worker, str(uuid4()), task.task_id, question=question)

    def decide(self, asked, decision):
        permission = asked.permission
        permissions.decide_permission(self.human, str(uuid4()), permission.permission_id, decision=decision,
                                      scope_sha256=permission.scope.digest, reason="Read it.")


@pytest.fixture
def team(estate):  # noqa: F811
    return Team(*estate)


@pytest.fixture
def read(team):
    client = TestClient(view.create_app(team.lead.root, package=source_package()))

    def read(query="", state="ok"):
        answer = client.get("/api/waiting" + query).json()
        assert answer["state"] == state, answer
        return answer.get("data")
    return read


def titles(data):
    return [(row["kind"], row["task_title"]) for row in data["waiting"]]


def test_both_kinds_of_every_team_come_in_one_list_oldest_first(team, read):
    assert read() == {"waiting": [], "more": False, "unread": [], "limit": 100}
    other = team.beside("another")
    hours, prices, plan = team.task("List the hours"), team.task("Add the prices"), other.task("Pick a plan")
    raised, merge = team.raise_(hours), team.ask(prices)
    spend = other.ask(plan, permissions.PermissionScope("spend", "20 USD for the plan", "Once"))
    data = read()
    assert titles(data) == [("question", "List the hours"), ("merge", "Add the prices"), ("spend", "Pick a plan")]
    assert (data["more"], data["unread"]) == (False, [])
    question, request, money = data["waiting"]
    worker, fleet = team.worker.caller, {"fleet": "example", "fleet_uid": team.lead.fleet_uid}
    assert question == {
        "kind": "question", **fleet, "task_id": hours.task_id, "task_title": "List the hours",
        "asked_at": question["asked_at"], "asked_by_uid": worker.uid, "asked_by_alias": worker.alias,
        "event_id": question["event_id"], "question": "Is the shop open on Sundays?"}
    assert raised.task_id == hours.task_id and question["event_id"].startswith("ev")
    assert request == {
        "kind": "merge", **fleet, "task_id": prices.task_id, "task_title": "Add the prices",
        "asked_at": request["asked_at"], "asked_by_uid": worker.uid, "asked_by_alias": worker.alias,
        "permission_id": merge.permission.permission_id, "target": MERGE.target,
        "project": "shop", "branch": "task/prices"}
    assert (money["permission_id"], money["target"], money["project"], money["branch"]) == (
        spend.permission.permission_id, "20 USD for the plan", None, None)
    assert money["asked_by_alias"] == "bot:another/worker", "a name both teams have is still this team's bot"
    assert titles(read("?fleet=another")) == [("spend", "Pick a plan")]
    assert titles(read("?fleet=all")) == titles(data)
    read("?fleet=nobody", state="unknown")


def test_a_merge_names_its_project_only_when_it_is_written_as_a_merge_request_is(team, read):
    shop = MERGE.target
    team.ask(team.task("Its own conditions"), permissions.PermissionScope("merge", shop, "And delete the branch"))
    team.ask(team.task("In its own words"), permissions.PermissionScope("merge", "The prices, please", "Once"))
    team.ask(team.task("A deploy"), permissions.PermissionScope("deploy", shop, MERGE.constraints))
    assert [(row["kind"], row["target"], row["project"], row["branch"]) for row in read()["waiting"]] == [
        ("merge", shop, None, None), ("merge", "The prices, please", None, None), ("deploy", shop, None, None)]


def test_an_answer_or_the_end_of_the_task_takes_a_row_off_the_list(team, read):
    allowed, declined, ended, moved = (team.task(f"Page {number}") for number in range(4))
    asked = {name: team.ask(task) for name, task in (("allowed", allowed), ("declined", declined))}
    team.ask(ended), team.ask(moved)
    answered, over = team.task("Which blue?"), team.task("Which red?")
    team.raise_(answered), team.raise_(over)
    assert len(read()["waiting"]) == 6
    team.decide(asked["allowed"], "approve")
    team.decide(asked["declined"], "decline")
    tasks.withdraw(team.lead, str(uuid4()), ended.task_id, reason="Not needed.")
    tasks.reassign(team.lead, str(uuid4()), moved.task_id, bot_id="other", reason="Another pair of eyes")
    tasks.progress(team.worker, str(uuid4()), answered.assignment_id, ReportPayload("progress", summary="The dark one."),
                   route=_manager_route(team.worker))
    tasks.withdraw(team.lead, str(uuid4()), over.task_id, reason="Not needed.")
    assert read() == {"waiting": [], "more": False, "unread": [], "limit": 100}


def test_an_old_request_and_an_old_question_stay_listed_when_the_board_has_moved_on(team, read):
    task = team.task("Older than two hundred tasks")
    team.ask(task), team.raise_(task)
    emit_batch(team.lead.root, [{"event_type": "work_item", "emitter": "t", "fleet": "example", "payload": {
        "work_item_id": f"wi_{number:032x}", "title": "Newer", "workstream_id": "ws-test",
        "created_by": "bot:example/manager"}} for number in range(200)])
    client = TestClient(view.create_app(team.lead.root, package=source_package()))
    board = client.get("/api/tasks").json()["data"]
    assert board["truncated"] and task.task_id not in {card["task_id"] for card in board["tasks"]}
    assert sorted(row["kind"] for row in read()["waiting"]) == ["merge", "question"]


def test_a_team_that_cannot_be_read_in_full_is_named_and_the_rest_still_comes(team, read):
    other = team.beside("another")
    damaged = team.ask(team.task("Its proof is damaged"))
    team.ask(team.task("Add the prices")), other.ask(other.task("Pick a plan"))
    (team.lead.root / "state/requests" / team.lead.fleet_uid / f"{damaged.request_id}.json").write_text("{")
    data = read()
    assert [row["task_title"] for row in data["waiting"]] == ["Add the prices", "Pick a plan"]
    assert data["unread"] == ["example"] and data["more"] is False
    assert read("?fleet=another")["unread"] == []


def test_a_task_whose_history_does_not_add_up_is_not_listed_as_clear(team, read):
    broken, asked = team.task("Its raise cannot be placed"), team.task("Its request cannot be placed")
    team.raise_(broken), team.ask(asked), team.ask(team.task("Add the prices"))
    fine = team.task("Another task")
    for task in (broken, asked):  # a later event that names another task's assignment
        team.conn.execute("UPDATE events SET assignment_id=? WHERE event_id=(SELECT event_id FROM events WHERE kind='task'"
                          " AND work_item_id=? ORDER BY ingest_seq LIMIT 1)", (fine.assignment_id, task.task_id))
    data = read()
    assert titles(data) == [("merge", "Add the prices")] and data["unread"] == ["example"]


def test_without_the_computers_own_id_no_team_reads_as_clear(team, read):
    team.beside("another")
    team.ask(team.task("Add the prices")), team.raise_(team.task("List the hours"))
    (team.lead.root / "state/host-uid").unlink()
    data = read()
    assert titles(data) == [("question", "List the hours")] and data["unread"] == ["another", "example"]


def test_a_long_list_keeps_the_oldest_and_says_there_are_more(team, read, monkeypatch):
    monkeypatch.setattr(view, "_WAITING_LIMIT", 2)
    for number in range(3):
        team.raise_(team.task(f"Question {number}"))
    data = read()
    assert [row["task_title"] for row in data["waiting"]] == ["Question 0", "Question 1"]
    assert (data["more"], data["limit"], data["unread"]) == (True, 2, [])


def test_a_team_with_nothing_to_ask_costs_no_task_read(team, read, monkeypatch):
    team.task("Quiet work")
    seen, real = [], view.read_tasks
    monkeypatch.setattr(view, "read_tasks", lambda conn, **scope: seen.append(scope["task_ids"]) or real(conn, **scope))
    assert read()["waiting"] == [] and seen == []
