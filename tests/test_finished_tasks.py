"""What the teams finished since a moment (``finished_tasks``), through ``/api/finished``."""

from dataclasses import replace
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from claudlobby import finished_tasks, task_operations as tasks, task_queries
from claudlobby.plane import view
from claudlobby.plane.emit_api import emit_batch
from claudlobby.plane.identity import resolve_party
from claudlobby.report_payload import ReportPayload
from claudlobby.task_state import TASK_EMITTER, TASK_MOVED
from tests.package_fixtures import source_package
from tests.test_plane_waiting import DAY, Team
from tests.test_task_operations import estate  # noqa: F401

EVER = "?since=2026-01-01T00:00:00Z"
COMMIT = "c" * 40


def end(team, title, at=None, step=tasks.complete, report=None, task=None):
    """One task that ended at ``at``, as its row's own text says it."""
    task = task or team.task(title)
    step(team.worker, str(uuid4()), task.assignment_id, report or ReportPayload("completed", summary=f"{title}: done."))
    if at:
        assert team.conn.execute("UPDATE events SET occurred_at=? WHERE work_item_id=? AND event IN ('completed', 'failed')",
                                 (at, task.task_id)).rowcount == 1
    return task


@pytest.fixture
def team(estate):  # noqa: F811
    return Team(*estate)


@pytest.fixture
def read(team):
    client = TestClient(view.create_app(team.lead.root, package=source_package()))

    def read(query=EVER, state="ok"):
        answer = client.get("/api/finished" + query).json()
        assert answer["state"] == state, answer
        return answer["data"] if state == "ok" else answer["remediation"]
    return read


def titles(data):
    return [row["task_title"] for row in data["finished"]]


def test_the_callers_midnight_decides_whatever_offset_a_row_was_written_with(team, read):
    end(team, "Yesterday, late", "2026-12-11T22:59:59.999999+00:00")
    end(team, "Just after midnight", "2026-12-11T23:00:00+00:00")
    end(team, "Seen from Auckland", "2026-12-12T13:30:00+13:00")  # 00:30 UTC
    end(team, "Seen from Honolulu", "2026-12-11T14:00:00-10:00")  # midnight UTC, and its text says the 11th
    # The rows were recorded in this order, all of them now: when a finish was recorded decides nothing.
    berlin = read("?since=2026-12-12T00:00:00%2B01:00")
    assert titles(berlin) == ["Seen from Auckland", "Seen from Honolulu", "Just after midnight"]
    assert titles(read("?since=2026-12-12T00:00:00Z")) == ["Seen from Auckland", "Seen from Honolulu"]
    assert titles(read("?since=2026-12-12T00:00:00.000%2B14:00"))[-1] == "Yesterday, late"
    assert berlin["since"] == "2026-12-12T00:00:00+01:00"


@pytest.mark.parametrize("query", [
    "", "?since=", "?since=today", "?since=2026-12-12", "?since=2026-12-12T00:00:00", EVER + "&state=open", EVER + "&cursor=x"])
def test_a_question_it_cannot_take_is_refused_and_never_answered_with_nothing(team, read, query):
    words = read(query, state="invalid")
    assert "zone" in words or "&" in query
    read(EVER + "&fleet=nobody", state="unknown")


def test_a_row_has_the_bots_words_its_links_and_the_review_that_was_recorded(team, read):
    uid = resolve_party(team.conn, "bot:example/reviewer", now=DAY, fleet_uid=team.lead.fleet_uid)
    bots = {**team.lead.bots, "reviewer": tasks.TaskActor(uid, "bot:example/reviewer")}
    fleet = team.lead.context.fleet
    team.lead = replace(team.lead, bots=bots, context=replace(team.lead.context, fleet=replace(
        fleet, bots={**fleet.bots, "reviewer": replace(fleet.bots["worker"], bot_id="reviewer")})))
    task = tasks.admit(team.lead, str(uuid4()), title="Add the prices", project_key="shop")
    checked = tasks.assign(team.lead, str(uuid4()), task.task_id, bot_id="reviewer")
    reviewer = replace(team.lead, caller=bots["reviewer"])
    for words in (f"CHANGES {'a' * 40}\nOne price is missing.", f"APPROVE {COMMIT}\nRight now."):
        tasks.progress(reviewer, str(uuid4()), checked.assignment_id, ReportPayload("progress", summary=words))
    given = tasks.reassign(team.lead, str(uuid4()), task.task_id, bot_id="worker", reason="Put it in.")
    pull = "https://github.com/owner/shop/pull/7"
    end(team, "", task=given, report=ReportPayload("completed", summary="w" * 281, pr_url=pull, pr_role="authored",
                                                   artifacts=("https://shop.example.test/prices",), issues=(pull,)))
    # The reviewer's words on work that was not its own are no review of this task.
    emit_batch(team.lead.root, [{"event_type": "task", "emitter": TASK_EMITTER, "fleet": "example", "payload": {
        "event": "progress", "work_item_id": task.task_id, "assignment_id": given.assignment_id,
        "actor": "bot:example/reviewer", "summary": f"CHANGES {'b' * 40}"}}])
    end(team, "No review")
    plain, row = read()["finished"]
    assert row == {
        "task_id": task.task_id, "task_title": "Add the prices", "fleet": "example", "fleet_uid": team.lead.fleet_uid,
        "project_key": "shop", "state": "completed", "finished_at": row["finished_at"],
        "finished_by_uid": team.worker.caller.uid, "finished_by_alias": "bot:example/worker",
        "summary": "w" * 279 + "…", "summary_state": "captured",
        "links": {"pr_url": pull, "pr_role": "authored", "artifacts": ["https://shop.example.test/prices"], "issues": [pull]},
        "review": {"by_alias": "bot:example/reviewer", "verdict": "approve", "at": row["review"]["at"], "commit": COMMIT}}
    assert plain["review"] is None and plain["summary"] == "No review: done."
    assert plain["links"] == {"pr_url": None, "pr_role": None, "artifacts": [], "issues": []}


def test_the_review_is_that_of_the_teams_own_checkers_whatever_they_are_called(team, read, monkeypatch):
    fleet = team.lead.context.fleet
    names = ("prue", "rhea")
    actors = {name: tasks.TaskActor(resolve_party(team.conn, f"bot:example/{name}", now=DAY, fleet_uid=team.lead.fleet_uid),
                                    f"bot:example/{name}") for name in names}
    team.lead = replace(team.lead, bots={**team.lead.bots, **actors}, context=replace(team.lead.context, fleet=replace(
        fleet, bots={**fleet.bots, **{name: replace(fleet.bots["worker"], bot_id=name) for name in names}})))
    task = tasks.admit(team.lead, str(uuid4()), title="Add the prices")
    given = tasks.assign(team.lead, str(uuid4()), task.task_id, bot_id="prue")
    for name, words in (("prue", f"CHANGES {COMMIT}"), ("rhea", f"APPROVE {COMMIT}")):
        if name == "rhea":
            given = tasks.reassign(team.lead, str(uuid4()), task.task_id, bot_id="rhea", reason="Look too.")
        tasks.progress(replace(team.lead, caller=actors[name]), str(uuid4()), given.assignment_id,
                       ReportPayload("progress", summary=words))
    end(team, "", task=tasks.reassign(team.lead, str(uuid4()), task.task_id, bot_id="worker", reason="Put it in."))
    assert read()["finished"][0]["review"] is None, "the settings can't be read: only a bot called reviewer is known"
    known = {"example": {"rhea"}}
    monkeypatch.setattr(view, "team_checkers", lambda root, installation: known)
    review = read()["finished"][0]["review"]
    assert (review["by_alias"], review["verdict"], review["commit"]) == ("bot:example/rhea", "approve", COMMIT)
    known["example"] = {"prue", "rhea"}
    review = read()["finished"][0]["review"]
    assert (review["by_alias"], review["verdict"]) == ("bot:example/prue", "changes")


def test_who_checks_a_teams_work_comes_from_the_committed_settings(monkeypatch, tmp_path):
    from claudlobby import active_config
    from claudlobby.config_plan import PlanError
    from claudlobby.plane.mission_read import team_checkers
    shop = "fleet:\n  bots:\n    kay:\n    prue:\n      role: reviewer\n    ivo:\n      role: engineer\n"
    older = "fleet:\n  manager: lead\n  bots:\n    lead: {}\n    reviewer:\n      role: ' '\n    rhea:\n      role: 'reviewer '\n"
    leads = "fleet:\n  manager: reviewer\n  bots:\n    reviewer: {}\n    ivo: {}\n"
    monkeypatch.setattr(active_config, "read_current_config", lambda root, installation: {"fleets": {
        name: {"fleet": text} for name, text in (("shop", shop), ("older", older), ("leads", leads))}})
    assert team_checkers(tmp_path, object()) == {"shop": {"prue"}, "older": {"reviewer", "rhea"}, "leads": set()}

    def unreadable(root, installation):
        raise PlanError("unreadable")
    monkeypatch.setattr(active_config, "read_current_config", unreadable)
    assert team_checkers(tmp_path, object()) == {} == team_checkers(tmp_path, None)


def test_words_a_team_keeps_private_say_so_and_so_do_its_links(team, read):
    (team.lead.root / "state/plane/capture.json").write_text('{"*": "metadata"}')
    end(team, "Add the prices")
    (row,) = read()["finished"]
    assert (row["summary"], row["summary_state"]) == (None, "withheld")
    assert (row["links"]["artifacts"], row["links"]["issues"]) == (None, None)


def test_only_an_end_the_tasks_own_history_accepts_is_listed_and_each_state_apart(team, read):
    done = end(team, "Done")
    end(team, "Failed", step=tasks.fail, report=ReportPayload("failed", reason="No permission."))
    tasks.withdraw(team.lead, str(uuid4()), team.task("Withdrawn").task_id, reason="Not needed.")
    given_back = team.task("Given back")
    tasks.return_assignment(team.worker, str(uuid4()), given_back.assignment_id, ReportPayload("blocked", reason="Not mine."))
    # A second finish of a finished task, as generic ingest would write it.
    emit_batch(team.lead.root, [{"event_type": "task", "emitter": TASK_EMITTER, "fleet": "example", "payload": {
        "event": "completed", "work_item_id": done.task_id, "assignment_id": done.assignment_id,
        "actor": "bot:example/other", "summary": "Again."}}])
    assert [(row["task_title"], row["summary"]) for row in read()["finished"]] == [("Done", "Done: done.")]
    assert [(row["task_title"], row["summary"]) for row in read(EVER + "&state=failed")["finished"]] == [
        ("Failed", "No permission.")]
    assert [(row["task_title"], row["summary"]) for row in read(EVER + "&state=cancelled")["finished"]] == [
        ("Withdrawn", "Not needed.")]


def test_a_team_that_cannot_be_read_is_named_and_the_others_still_come(team, read):
    other = team.beside("another")
    end(team, "Its team is unreadable"), end(other, "Pick a plan")
    assert titles(read()) == ["Pick a plan", "Its team is unreadable"]
    assert titles(read(EVER + "&fleet=another")) == ["Pick a plan"]
    emit_batch(team.lead.root, [{"event_type": "system", "emitter": TASK_EMITTER, "fleet": "example", "payload": {
        "event": TASK_MOVED, "subject_kind": "fleet", "subject": "example", "data": {"task_id": "not a move"}}}])
    data = read()
    assert (titles(data), data["unread"], data["more"]) == (["Pick a plan"], ["example"], False)
    assert read(EVER + "&fleet=another")["unread"] == []


def test_a_finish_nobody_can_judge_names_its_team(team, read):
    task = end(team, "Written by a version nobody knows")
    team.conn.execute("UPDATE events SET emitter='claudlobby.tasks.v9' WHERE event='completed' AND work_item_id=?",
                      (task.task_id,))
    data = read()
    assert (data["finished"], data["unread"]) == ([], ["example"])


def test_pages_follow_each_other_without_a_gap_or_a_repeat(team, read, monkeypatch):
    monkeypatch.setattr(finished_tasks.list_finished, "__kwdefaults__",
                        {**finished_tasks.list_finished.__kwdefaults__, "limit": 2})
    for number in range(5):  # two of them at the very same moment
        end(team, f"Page {number}", f"2026-12-12T0{max(number, 1)}:00:00+00:00")
    seen, query = [], EVER
    while query:
        data = read(query)
        seen.append(titles(data))
        assert data["more"] is (data["next_cursor"] is not None)
        query = data["more"] and f"{EVER}&cursor={data['next_cursor']}"
        if len(seen) == 1:
            end(team, "Finished while the page was turned")
            read(f"?since=2026-02-01T00:00:00Z&cursor={data['next_cursor']}", state="invalid")
    assert seen == [["Page 4", "Page 3"], ["Page 2", "Page 1"], ["Page 0"]]


def test_it_reads_only_what_ended_since_then(team, read, monkeypatch):
    end(team, "Old", "2026-12-01T00:00:00+00:00")
    new = end(team, "New", "2026-12-12T00:00:00+00:00")
    seen, real = [], finished_tasks.read_tasks
    monkeypatch.setattr(finished_tasks, "read_tasks",
                        lambda conn, **scope: seen.append(scope["task_ids"]) or real(conn, **scope))
    assert titles(read("?since=2026-12-11T00:00:00Z")) == ["New"] and seen == [[new.task_id]]
    plan = " ".join(row[3] for row in team.conn.execute(
        "EXPLAIN QUERY PLAN " + finished_tasks._ENDED_SQL, {"floor": "2026-12-10T00:00:00", "events": '["completed"]'}))
    assert "idx_events_actor (actor_uid=? AND occurred_at>?)" in plan and "idx_events_kind_seq (kind=? AND ingest_seq>?)" in plan
    assert "SCAN e" not in plan and "SCAN b" not in plan and "SCAN w" not in plan


def test_an_end_that_names_nobody_is_listed_and_names_nobody(team, read):
    task = team.task("Ended by an older tool")
    emit_batch(team.lead.root, [{"event_type": "task", "emitter": "older-tool", "fleet": "example", "payload": {
        "event": "completed", "work_item_id": task.task_id, "assignment_id": task.assignment_id}}])
    (row,) = read()["finished"]
    assert (row["task_title"], row["finished_by_uid"], row["finished_by_alias"]) == ("Ended by an older tool", None, None)
    assert (row["summary"], row["summary_state"]) == (None, "missing")


def test_links_come_only_from_the_report_that_ended_the_task(team, read):
    task = end(team, "Linked", report=ReportPayload("completed", summary="Done.", artifacts=("https://shop.example.test/a",)))
    assert read()["finished"][0]["links"]["artifacts"] == ["https://shop.example.test/a"]
    team.conn.execute("UPDATE communications SET sender_uid=? WHERE work_item_id=? AND message_class='report'",
                      (team.lead.caller.uid, task.task_id))
    assert read()["finished"][0]["links"]["artifacts"] is None


def test_the_next_page_is_found_however_many_teams_the_computer_has(team):
    end(team, "One"), end(team, "Two")
    fleets = {team.lead.fleet_uid: "example", **{f"fleet_{number:032x}": f"team{number}" for number in range(200)}}
    first = finished_tasks.list_finished(team.conn, fleets=fleets, since="2026-01-01T00:00:00Z", limit=1)
    fleets["fleet_" + "f" * 32] = "a team that came between the pages"
    second = finished_tasks.list_finished(team.conn, fleets=fleets, since="2026-01-01T00:00:00Z", limit=1, cursor=first.next_cursor)
    assert [first.items[0]["task_title"], second.items[0]["task_title"]] == ["Two", "One"] and second.next_cursor is None


def test_the_moment_a_list_began_at_is_read_back_from_its_cursor():
    moment = "2026-02-01T00:00:00.000000Z"
    made = task_queries._cursor({"query": "finished-v1", "since": moment}, (3, "ev_1"))
    assert task_queries.cursor_since(made) == moment
    for cursor in (None, "", "x", "!" * 5000, task_queries._cursor({"since": "today"}, (3, "ev_1")),
                   task_queries._cursor({"query": "finished-v1"}, (3, "ev_1"))):
        assert task_queries.cursor_since(cursor) is None
