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
from claudlobby.task_questions import withdraw_question
from claudlobby.task_state import TASK_EMITTER, TASK_MOVED
from tests.package_fixtures import source_package
from tests.test_task_operations import _manager_route, estate  # noqa: F401

DAY = "2026-12-12T00:00:00Z"
MERGE = git_projects.merge_scope("shop", "task/prices", "b" * 40)


class Team:
    """One team's lead and worker on the computer, and what they ask a person."""

    def __init__(self, ctx, conn):
        self.lead, self.conn = ctx, conn
        self.worker = replace(ctx, caller=ctx.bots["worker"])
        uid = resolve_party(conn, "human:owner", now=DAY)
        self.human = replace(ctx, caller=tasks.TaskActor(uid, "human:owner"), caller_fleet_uid=None)

    def beside(self, name):
        """A second team on the same computer, with bots of the same names."""
        fleet_uid = resolve(self.conn, "fleet", name, now=DAY)
        bots = {bot: tasks.TaskActor(resolve_party(self.conn, f"bot:{name}/{bot}", now=DAY, fleet_uid=fleet_uid),
                                     f"bot:{name}/{bot}") for bot in self.lead.bots}
        context = replace(self.lead.context, fleet=replace(self.lead.context.fleet, name=name))
        return Team(replace(self.lead, context=context, fleet_uid=fleet_uid, caller_fleet_uid=fleet_uid,
                            caller=bots["manager"], bots=bots), self.conn)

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
        "event_id": question["event_id"], "question_id": question["event_id"], "cannot_answer": None,
        "asker_uid": worker.uid, "asker_alias": worker.alias, "choices": None,
        "question": "Is the shop open on Sundays?"}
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
    question, = read()["waiting"]
    assert question["task_id"] == answered.task_id, "work that goes on answers no question"
    withdraw_question(team.worker, str(uuid4()), question["question_id"])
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


def test_a_record_nobody_can_read_hides_only_its_own_team(team, read):
    other = team.beside("another")
    team.raise_(team.task("List the hours")), other.ask(other.task("Pick a plan"))
    emit_batch(team.lead.root, [{"event_type": "system", "emitter": TASK_EMITTER, "fleet": "example", "payload": {
        "event": TASK_MOVED, "subject_kind": "fleet", "subject": "example", "data": {"task_id": "not a move"}}}])
    data = read()
    assert titles(data) == [("merge", "Pick a plan")] and data["unread"] == ["example"]


def test_a_title_is_shown_as_written_and_a_long_text_says_that_it_is_cut(team, read):
    team.raise_(team.task("Add the prices | then: drop the old ones"))
    team.raise_(team.task("t" * 200_000), "q" * 4000)
    team.raise_(team.task("t" * 300), "q" * 2000)
    whole, cut, fits = read()["waiting"]
    assert whole["task_title"] == "Add the prices | then: drop the old ones"
    assert (cut["task_title"], cut["question"]) == ("t" * 299 + "…", "q" * 1999 + "…")
    assert (fits["task_title"], fits["question"]) == ("t" * 300, "q" * 2000)


@pytest.mark.parametrize("ask", ["raise_", "ask"])
def test_what_a_task_asks_when_its_history_does_not_add_up_is_never_taken_for_nothing(team, read, ask):
    broken, fine = team.task("Its history names another task"), team.task("Another task")
    tasks.accept(team.worker, str(uuid4()), broken.assignment_id)
    getattr(team, ask)(broken)
    assert len(read()["waiting"]) == 1
    # its first event names the other task's assignment
    assert team.conn.execute("UPDATE events SET assignment_id=? WHERE event_id=(SELECT event_id FROM events WHERE"
                             " kind='task' AND work_item_id=? ORDER BY ingest_seq LIMIT 1)",
                             (fine.assignment_id, broken.task_id)).rowcount == 1
    assert read() == {"waiting": [], "more": False, "unread": ["example"], "limit": 100}


@pytest.mark.parametrize("ask", ["raise_", "ask"])
def test_an_ended_task_waits_for_nobody_whatever_its_history_says(team, read, ask):
    task = team.task("Written by a version nobody knows")
    getattr(team, ask)(task)
    written_by = lambda emitter: team.conn.execute(  # noqa: E731
        "UPDATE work_items SET emitter=? WHERE work_item_id=?", (emitter, task.task_id))
    written_by("claudlobby.tasks.v9")
    assert read()["unread"] == ["example"]
    written_by(TASK_EMITTER)
    tasks.withdraw(team.lead, str(uuid4()), task.task_id, reason="Not needed.")
    written_by("claudlobby.tasks.v9")
    assert read() == {"waiting": [], "more": False, "unread": [], "limit": 100}


def test_without_the_computers_own_id_no_team_reads_as_clear(team, read):
    team.beside("another")
    team.ask(team.task("Add the prices")), team.raise_(team.task("List the hours"))
    (team.lead.root / "state/host-uid").unlink()
    data = read()
    assert titles(data) == [("question", "List the hours")] and data["unread"] == ["another", "example"]


@pytest.mark.parametrize("ask", ["raise_", "ask"])
def test_a_long_list_keeps_the_oldest_and_says_there_are_more(team, read, monkeypatch, ask):
    monkeypatch.setattr(view, "_WAITING_LIMIT", 2)
    for number in range(4):
        getattr(team, ask)(team.task(f"Page {number}"))
    data = read()
    assert [row["task_title"] for row in data["waiting"]] == ["Page 0", "Page 1"]
    assert (data["more"], data["limit"], data["unread"]) == (True, 2, [])


def test_requests_nobody_can_approve_do_not_push_out_an_older_one(team, read, monkeypatch):
    monkeypatch.setattr(view, "_WAITING_LIMIT", 2)
    team.ask(team.task("Add the prices"))
    for number in range(3):
        given_up = team.task(f"Given up {number}")
        team.ask(given_up)
        tasks.withdraw(team.lead, str(uuid4()), given_up.task_id, reason="Not needed.")
    data = read()
    assert titles(data) == [("merge", "Add the prices")] and (data["more"], data["unread"]) == (False, [])


def test_the_order_is_by_the_moment_and_not_by_how_a_time_is_written(team, read):
    for title, written in (("Second", "2026-12-11T23:30:00+00:00"), ("First", "2026-12-12T01:00:00+02:00"),
                           ("Third", "2026-12-11T23:45:00Z")):
        team.raise_(team.task(title))
        team.conn.execute("UPDATE events SET occurred_at=? WHERE event='escalated' AND ingest_seq="
                          "(SELECT max(ingest_seq) FROM events WHERE event='escalated')", (written,))
    assert [row["task_title"] for row in read()["waiting"]] == ["First", "Second", "Third"]


def test_a_team_with_nothing_to_ask_costs_no_task_read(team, read, monkeypatch):
    team.task("Quiet work")
    seen, real = [], view.read_tasks
    monkeypatch.setattr(view, "read_tasks", lambda conn, **scope: seen.append(scope["task_ids"]) or real(conn, **scope))
    assert read()["waiting"] == [] and seen == []
