"""`project show`: below what a project is, how it stands: what waits for a person, its goals and its tasks."""
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import (goal_tasks, project_work, review_queries, task_operations as tasks,
                        task_permissions as permissions, workstream_operations as ws)
from claudlobby.brief import plane_session
from claudlobby.command_result import CommandFailure
from claudlobby.commands import workstream
from claudlobby.config import ProjectConfig
from claudlobby.plain_words import visible
from claudlobby.plane.db import db_file
from claudlobby.report_payload import ReportPayload
from claudlobby.workstreams import plane_workstreams
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_goal_tasks import Goal
from tests.test_releases import installed  # noqa: F401
from tests.test_task_move_cli import readers  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_read_cli import _PULL
from tests.test_task_state import _assignment
from tests.test_task_write_cli import _call, active  # noqa: F401
from tests.test_workstream_backfill_cli import _text


class Shop(Goal):
    """A team with two projects and a folder, and a goal of no project (``id``)."""

    def __init__(self, ctx, conn):
        ctx.context.fleet.projects.update(blog=ProjectConfig("blog", "Blog", repos=["owner/blog"]),
                                          notes=ProjectConfig("notes", "/srv/notes", directory="/srv/notes"))
        super().__init__(ctx, conn)

    def goal(self, title, name=None, project="shop", step=None):
        return ws.apply(self.ctx, "open", {"title": title, "id": name, "project": project, "owner": None, "next": step},
                        request_id=str(uuid4())).workstream_ids[0]

    def task(self, title, goal=None, project="shop"):
        return tasks.admit(self.ctx, str(uuid4()), title=title, workstream_id=goal, project_key=project).task_id

    def hand(self, task_id, bot="worker"):
        given = tasks.assign(self.ctx, str(uuid4()), task_id, bot_id=bot).assignment_id
        tasks.accept(self.as_bot(bot), str(uuid4()), given)
        return given

    def done(self, title, goal=None, **said):
        return self.end(self.task(title, goal), **said)

    def end(self, task_id, how=tasks.complete, **said):
        given = self.hand(task_id)
        if how is tasks.complete:
            self.report(given, how, **said)
        else:
            how(self.as_bot("worker"), str(uuid4()), given, ReportPayload("failed", reason="It can't be done."))
        return task_id

    def stands(self, key="shop"):
        """What the command shows of the project, and its lines."""
        paths = self.ctx.context.paths
        session, note = plane_session(paths, "example")
        assert note is None
        with session:
            session.conn.execute("BEGIN")
            work = project_work.read_project(
                session.conn, key, registry=lambda held: plane_workstreams(paths, session, tasks=held)[0],
                root=self.ctx.root, host_uid=self.ctx.host_uid, fleet_uid=self.ctx.fleet_uid)
        return work, project_work.project_lines(work, "example")


@pytest.fixture
def shop(estate):  # noqa: F811
    return Shop(*estate)


def _day(shop, task_id):
    return project_work.day(next(row["ended_at"] or row["since"] for row in shop.stands()[0]["tasks"]
                                 if row["task_id"] == task_id))


def test_a_project_tells_what_waits_its_goals_who_has_each_task_and_what_ended_last(shop):
    checkout = shop.goal("Checkout in two steps", "ws-checkout", step="receipt mail")
    basket, stock, form, mail = (shop.task(title, checkout) for title in
                                 ("Basket", "Stock count", "Address form", "Receipt mail"))
    shop.end(basket, pr_url=_PULL + "9")
    shop.end(stock)
    shop.hand(form)
    shop.ask(form, "Keep the old form for guests?")
    shop.hand(mail, "other")
    refund = shop.task("Refund page")
    shop.goal("Faster search", "ws-search", step="pick an index")

    work, lines = shop.stands()
    question = work["tasks"][0]["waits_for_person"][0]["question_id"]
    assert question.startswith("ev_") and lines == [
        "waits for a person: 1",
        "  Address form | worker | question: Keep the old form for guests?",
        f"    {form} | {question}",
        "open goals: 2",
        "  ws-search | Faster search | no task yet | next: pick an index",
        "  ws-checkout | Checkout in two steps | 2 of 4 ended | next: receipt mail",
        "in work: 1",
        f"  Receipt mail | other since {_day(shop, mail)}, active",
        "queued: 1",
        f"  Refund page | nobody since {_day(shop, refund)}",
        "ended: 2",
        f"  Stock count | completed {_day(shop, stock)} | no pull request",
        f"  Basket | completed {_day(shop, basket)} | {_PULL}9"]
    assert work["tasks"][-1]["pull_requests"] == [{"url": _PULL + "9"}]
    assert work["state"] == "read" and work["left_out"] == {"goals": 0, "open": 0, "ended": 0}
    assert [goal["workstream_id"] for goal in work["goals"]] == ["ws-search", "ws-checkout"]
    assert work["goals"][1]["open_task_ids"] == [form, mail]
    assert work["counts"] == {"goals": 2, "goals_waiting": 0, "tasks": 5, "waiting": 1, "in_work": 1, "queued": 1,
                              "unresolved": 0, "ended": 2}


def test_a_task_goes_by_its_own_project_else_by_its_goals_and_the_rest_is_only_counted(shop):
    ours = shop.goal("Of the shop")
    named, by_goal = shop.task("Names it"), shop.task("Its goal names it", ours, project=None)
    shop.task("Of the blog", project="blog")
    shop.task("Of none", project=None)
    shop.finish(shop.task("Of none and ended", project=None))
    work, lines = shop.stands()
    assert {row["task_id"] for row in work["tasks"]} == {named, by_goal}
    assert work["open_without_project"] == 1
    assert lines[-1] == "open tasks that name no project: 1. All: claudlobby task list"


def test_the_tasks_of_an_archived_goal_keep_its_project(shop):
    ended = {key: shop.end(shop.task(f"Of the {key}", shop.goal(f"Goal of the {key}", project=key), project=None))
             for key in ("shop", "blog")}
    before = {key: shop.stands(key) for key in ended}
    ws.apply(shop.ctx, "prune", {}, request_id=str(uuid4()))
    for key, task_id in ended.items():
        assert shop.stands(key) == before[key]
        work, lines = before[key]
        assert [row["task_id"] for row in work["tasks"]] == [task_id]
        day = project_work.day(work["tasks"][0]["ended_at"])
        assert lines == ["ended: 1", f"  Of the {key} | completed {day} | no pull request"]


def test_a_goal_over_two_projects_stands_in_both_with_only_the_tasks_of_the_one_that_is_shown(shop):
    ours, theirs = shop.task("Shop part", shop.id), shop.task("Blog part", shop.id, project="blog")
    for key, task_id in (("shop", ours), ("blog", theirs)):
        work, lines = shop.stands(key)
        assert [row["task_id"] for row in work["tasks"]] == [task_id]
        # The ID says every word of the title, so the line has no title.
        assert "  ws-win-back-the-tees-page | 0 of 2 ended | no next step" in lines
        assert work["goals"][0]["title"] == "Win back the tees page"
    assert shop.stands("notes")[0]["goals"] == []


def test_a_goal_is_what_somebody_opened_by_name_and_only_while_it_is_open(shop):
    over = shop.goal("Is over")
    shop.done("Its only task", over)
    stopped = shop.goal("Was stopped")
    shop.close(stopped)
    alone = shop.task("Has a workstream of its own")
    work, _ = shop.stands()
    assert (work["goals"], work["counts"]["goals"]) == ([], 0)
    assert alone in {row["task_id"] for row in work["tasks"]}


def test_only_a_recorded_question_request_or_wait_on_a_person_waits_for_one(shop):
    wanted = shop.task("Ready to go")
    shop.hand(wanted)
    request = shop.request(wanted)
    stuck = shop.task("Waits for its lead")
    tasks.block(shop.as_bot("worker"), str(uuid4()), shop.hand(stuck), ReportPayload("blocked", reason="Which one?"))
    person, bot = shop.goal("Waits for a person", "ws-person"), shop.goal("Waits for a bot", "ws-bot")
    for goal, actor in ((person, "human:owner"), (bot, "bot:example/other")):
        ws.apply(shop.ctx, "block", {"id": goal, "note": "Which of the two?", "on": actor}, request_id=str(uuid4()))
    work, lines = shop.stands()
    assert lines[:5] == ["waits for a person: 2",
                         "  ws-person | the goal waits for human:owner: Which of the two?",
                         f"  Ready to go | worker | asks to merge: {_PULL}12", f"    {wanted} | {request}",
                         "open goals: 2"]
    assert work["counts"]["waiting"] == 1 and work["goals"][0]["waiting_on"] == "human:owner"
    assert f"  Waits for its lead | worker since {_day(shop, stuck)}, blocked" in lines


def test_a_task_that_waits_for_two_things_shows_the_first_and_says_how_many(shop):
    asked = shop.task("Two at once")
    shop.hand(asked)
    shop.request(asked)
    shop.ask(asked, "Which one?")
    assert shop.stands()[1][:2] == ["waits for a person: 1", "  Two at once | worker | question (1 of 2): Which one?"]


def test_since_is_when_its_holder_got_it_or_when_it_was_given_back(shop):
    task_id = shop.task("Goes back and forth")

    def since():
        return shop.stands()[0]["tasks"][0]["since"]
    admitted, given = since(), shop.hand(task_id)
    handed = since()
    tasks.block(shop.as_bot("worker"), str(uuid4()), given, ReportPayload("blocked", reason="Which one?"))
    assert admitted < handed == since()
    tasks.return_assignment(shop.as_bot("worker"), str(uuid4()), given, ReportPayload("blocked", reason="Not mine."))
    assert handed < since() and shop.stands()[1][0] == "queued: 1"


def test_a_long_project_shows_the_first_of_each_and_the_last_line_counts_the_rest(shop):
    goals = [shop.goal(f"Goal {number}", f"ws-goal-{number}") for number in range(7)]
    queued = [shop.task(f"Part {number}") for number in range(12)]
    shop.ask(queued[11])
    ended = [shop.done(f"Done {number}") for number in range(4)] + [shop.done("Failed", how=tasks.fail)]
    work, lines = shop.stands()
    assert [goal["workstream_id"] for goal in work["goals"]] == goals[:1:-1]
    assert [row["task_id"] for row in work["tasks"]] == [queued[11], *queued[:9], *ended[:1:-1]]
    assert work["left_out"] == {"goals": 2, "open": 2, "ended": 2}
    assert "open goals: 7" in lines and "queued: 11" in lines and "ended: 5" in lines
    assert any(line.startswith("  Failed | failed ") for line in lines)
    assert lines[-1] == ("not shown: 2 goals (claudlobby workstream list), 2 open and 2 ended tasks "
                         "(claudlobby task list --state all)")


def test_a_goal_that_waits_for_a_person_is_counted_also_when_it_is_not_shown(shop):
    for number in range(6):
        ws.apply(shop.ctx, "block", {"id": shop.goal(f"Goal {number}", f"ws-goal-{number}"), "note": "Which one?",
                                     "on": "human:owner"}, request_id=str(uuid4()))
    work, lines = shop.stands()
    assert [line for line in lines if not line.startswith("  ")] == [
        "waits for a person: 6", "open goals: 6", "not shown: 1 goal (claudlobby workstream list)"]
    assert work["counts"]["goals_waiting"] == 6 and len(work["goals"]) == 5


def test_a_line_has_80_characters_and_only_words_are_cut(shop):
    long = "\x1b[2J" + "many words " * 12
    goal = shop.goal(long, "ws-checkout", step="then " + long)
    ended, asked, held = (shop.task(long, goal) for _ in range(3))
    shop.end(ended, pr_url=_PULL + "9")
    shop.hand(asked)
    shop.ask(asked, "is it " + long)
    shop.hand(held)
    _, lines = shop.stands()
    question, about, busy, last = lines[1], lines[4], lines[6], lines[8]
    assert max(map(len, lines[:8])) <= 80 and not any("\x1b" in line for line in lines)
    written = visible("\x1b[2J")
    assert question.startswith(f"  {written}many words") and f" | worker | question: is it {written}" in question
    assert about.startswith(f"  ws-checkout | {written}many") and f" | 1 of 3 ended | next: then {written}" in about
    assert "… | worker since " in busy and busy.endswith(", active")
    # An address, an ID and what a request asks for are never cut, so a line with a long one is longer.
    assert last.endswith(f"… | completed {_day(shop, ended)} | {_PULL}9")
    name = shop.goal("Its ID stays whole", "ws-" + "long-" * 11 + "id", step="then this and that")
    assert any(line.startswith(f"  {name} | Its ID stays whole | ") for line in shop.stands()[1])
    target = "the page " + "of the shop " * 9 + "in May"
    permissions.request_permission(shop.as_bot("worker"), str(uuid4()), held, reason="It is ready.",
                                   scope=permissions.PermissionScope("deploy", target, "Only this page."))
    assert any(line.endswith(f"… | worker | asks to deploy: {target}") for line in shop.stands()[1])


def test_a_team_that_keeps_no_texts_gets_the_words_the_other_reads_use(shop):
    (shop.ctx.root / "state/plane/capture.json").write_text('{"*": "metadata"}')
    asked = shop.task("New prices")
    shop.hand(asked)
    shop.ask(asked)
    _, lines = shop.stands()
    assert lines[1] == "  New prices | worker | question: (its words are not on record)"
    ws.apply(shop.ctx, "block", {"id": shop.goal("Prices", "ws-prices"), "note": "Which one?", "on": "human:owner"},
             request_id=str(uuid4()))
    assert "  ws-prices | the goal waits for human:owner: (its note is not on record)" in shop.stands()[1]


def test_what_cannot_be_read_gets_a_plain_word_and_the_rest_still_shows(shop):
    untitled, broken = shop.task("To be blank"), shop.done("Its report is damaged")
    asked, twice = shop.task("Request is damaged"), shop.task("Two hold it")
    shop.hand(asked)
    request = shop.request(asked)
    shop.decline(request)
    shop.hand(twice)
    for table in ("events", "work_items"):
        shop.conn.execute(f"DROP TRIGGER IF EXISTS {table}_no_update")
    shop.conn.execute("UPDATE events SET detail='{' WHERE work_item_id=? AND source_ref LIKE 'report:%'", (broken,))
    shop.conn.execute("UPDATE events SET detail='{' WHERE source_ref=? AND event<>'permission_requested'",
                      ("permission:" + request,))
    shop.conn.execute("UPDATE work_items SET title='' WHERE work_item_id=?", (untitled,))
    _assignment(shop.conn, "asg_" + "f" * 32, twice, fleet_uid=shop.ctx.fleet_uid)  # nothing says which one holds it
    shop.conn.commit()
    lines = shop.stands()[1]
    assert f"  (no title) | nobody since {_day(shop, untitled)}" in lines
    assert (f"  Request is damaged | worker since {_day(shop, asked)}, active"
            " | not every request for a yes can be read") in lines
    assert lines[lines.index("unresolved: 1") + 1] == "  Two hold it | its record doesn't add up"
    assert f"  Its report is damaged | completed {_day(shop, broken)} | a report can't be read" in lines


def test_a_merge_into_a_project_kept_on_this_computer_stands_where_a_pull_request_would(shop, monkeypatch):
    task_id = shop.done("Kept here")
    merge = {"task_id": task_id, "project": "shop", "branch": "feat/kept", "commit": "0123456789abcdef" + "0" * 24}
    monkeypatch.setattr(goal_tasks, "recorded_merges",
                        lambda conn, root, *, after, wanted: [one for one in [merge] if wanted(one)])
    assert shop.stands()[1] == [
        "ended: 1", f"  Kept here | completed {_day(shop, task_id)} | merged into main of shop at 0123456789ab"]


def test_several_pull_requests_show_the_newest_as_recorded_and_count_the_others(shop):
    task_id = shop.task("Two of them")
    given = shop.hand(task_id)
    shop.report(given, pr_url=_PULL + "9")
    shop.report(given, tasks.complete, pr_url=_PULL + "10")
    assert shop.stands()[1] == ["ended: 1", f"  Two of them | completed {_day(shop, task_id)} | {_PULL}10 and 1 more"]


def test_a_project_without_work_gets_one_sentence_and_a_folder_goes_by_its_key(shop):
    assert shop.stands("notes")[1] == ["No goal and no task is recorded for it."]
    task_id = shop.task("Sort the notes", project="notes")
    work, lines = shop.stands("notes")
    assert [row["task_id"] for row in work["tasks"]] == [task_id] and lines[0] == "queued: 1"


@pytest.fixture
def declared(readers):  # noqa: F811
    """The root of a team that has one project, ``shop``."""
    (readers[0] / "projects.yaml").write_text("projects:\n  shop:\n    title: Shop\n    repos: [owner/shop]\n")
    return readers[0]


def test_the_command_adds_one_field_asks_github_nothing_and_the_list_stays(declared, monkeypatch, capsys):
    root = declared

    def asked(*_args):
        raise AssertionError("GitHub was asked")
    monkeypatch.setattr(goal_tasks, "ask_github", asked)
    monkeypatch.setattr(review_queries, "pr_outcomes_by_task", asked)
    before = _text(capsys, root, "project", "show", "shop")
    assert before[-1] == "No goal and no task is recorded for it."
    # The team's published configuration doesn't have the project yet.
    monkeypatch.setattr(tasks, "_scope_links", lambda *_args: None)
    task_id = _call(capsys, root, "task", "admit", "--title", "New photos", "--project", "shop",
                    "--request-id", str(uuid4()))["data"]["task_id"]
    shown = _call(capsys, root, "project", "show", "shop")["data"]
    listed = _call(capsys, root, "project", "list")["data"]
    assert shown["project"] in listed["items"] and set(shown) - {"context", "project"} == {"work"}
    assert "work" not in listed
    (row,) = shown["work"]["tasks"]
    assert (row["task_id"], row["group"], shown["work"]["state"]) == (task_id, "queued", "read")
    lines = _text(capsys, root, "project", "show", "shop")
    assert lines[:len(before) - 1] == before[:-1]
    assert lines[len(before) - 1:] == ["queued: 1", f"  New photos | nobody since {project_work.day(row['since'])}"]


@pytest.mark.parametrize("fault, said", [("gone", ""), ("older", "the record is older than this version reads"),
                                         ("newer", "the record is newer than this version reads"),
                                         ("refused", "this caller reads no goal here")])
def test_an_unreadable_record_leaves_the_configuration_and_says_why(fault, said, declared, monkeypatch, capsys):
    root = declared
    good = _call(capsys, root, "project", "show", "shop")["data"]["project"]
    if fault == "gone":
        db_file(root).rename(root / "elsewhere.db")
    elif fault != "refused":
        by = {"older": -1, "newer": 1}[fault]
        with sqlite3.connect(db_file(root)) as conn:
            conn.execute(f"PRAGMA user_version = {conn.execute('PRAGMA user_version').fetchone()[0] + by}")
    else:
        def refused(_args):
            raise CommandFailure("conflict", "this caller reads no goal here")
        monkeypatch.setattr(workstream, "_scope", refused)
    shown = _call(capsys, root, "project", "show", "shop")["data"]
    assert shown["project"] == good and shown["work"]["state"] == "unavailable" and set(shown["work"]) == {
        "state", "reason"}
    last = _text(capsys, root, "project", "show", "shop")[-1]
    assert last == f"How it stands can't be read: {shown['work']['reason']}."
    assert shown["work"]["reason"] == said or fault == "gone" and shown["work"]["reason"]


def test_the_example_configuration_has_no_record_and_says_so(declared, capsys):
    key = _text(capsys, declared, "--seed", "project", "list")[1].split("\t")[0]
    assert "How it stands can't be read: the example configuration has no record." in _text(
        capsys, declared, "--seed", "project", "show", key)
