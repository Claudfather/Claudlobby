"""`workstream show`: how far a goal is, by its tasks, and what waits for a person first."""
from dataclasses import replace
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks, task_permissions as permissions, workstream_operations as ws
from claudlobby.brief import plane_session
from claudlobby.plane import view
from claudlobby.plane.identity import resolve_party
from claudlobby.report_payload import ReportPayload
from claudlobby.workstreams import blocked_waits, format_list, format_show, plane_workstreams
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_goals_read import Team
from tests.test_project_merge import _commit, _merged, shop  # noqa: F401
from tests.test_releases import installed  # noqa: F401
from tests.test_task_move_cli import readers  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_read_cli import _PULL, MERGED, OPEN, github  # noqa: F401
from tests.test_task_write_cli import _call, active  # noqa: F401
from tests.test_task_state import _assignment
from tests.test_workstream_backfill import _open
from tests.test_workstream_backfill_cli import _text


SCOPE = permissions.PermissionScope("merge", _PULL + "12", "Only this head.")


class Goal(Team):
    def __init__(self, ctx, conn):
        super().__init__(ctx, conn)
        self.id = _open(ctx, "Win back the tees page")

    def as_bot(self, bot):
        return replace(self.ctx, caller=self.ctx.bots[bot])

    def human(self):
        uid = resolve_party(self.conn, "human:owner", now="2026-10-11T00:00:00Z", fleet_uid=self.ctx.fleet_uid)
        return replace(self.ctx, caller=tasks.TaskActor(uid, "human:owner"), caller_fleet_uid=None)

    def give(self, title, bot="worker"):
        """A task of the goal in the hands of ``bot``, as (task, assignment)."""
        task_id = self.task(title, self.id)
        given = tasks.assign(self.ctx, str(uuid4()), task_id, bot_id=bot).assignment_id
        tasks.accept(self.as_bot(bot), str(uuid4()), given)
        return task_id, given

    def report(self, given, how=tasks.progress, bot="worker", **said):
        status = "completed" if how is tasks.complete else "progress"
        role = {"pr_role": "authored"} if "pr_url" in said else {}
        how(self.as_bot(bot), str(uuid4()), given, ReportPayload(status, summary="Written down.", **role, **said))

    def ask(self, task_id, question="Which photo goes first?"):
        return tasks.escalate(self.as_bot("worker"), str(uuid4()), task_id, question=question)

    def request(self, task_id):
        return permissions.request_permission(self.as_bot("worker"), str(uuid4()), task_id, scope=SCOPE,
                                              reason="It is ready.").permission.permission_id

    def decline(self, permission_id):
        permissions.decide_permission(self.human(), str(uuid4()), permission_id, decision="decline",
                                      scope_sha256=SCOPE.digest, reason="Not now.")

    def look(self, goal=None, **more):
        """The goal's row and its tasks, over the connection that the command reads them with."""
        from claudlobby.goal_tasks import read_goal

        session, note = plane_session(self.ctx.context.paths, "example")
        assert note is None
        with session:
            rows, note = plane_workstreams(self.ctx.context.paths, session)
            assert note is None
            entry = rows[goal or self.id]
            return entry, read_goal(session.conn, entry["task_ids"], root=self.ctx.root, host_uid=self.ctx.host_uid,
                                    fleet_uid=self.ctx.fleet_uid, **more)

    def read(self, goal=None, **more):
        """What the command prints with --json, and its lines."""
        from claudlobby.goal_tasks import ask_github

        entry, found = self.look(goal, **more)
        ask_github(found)
        return found, format_show(entry, found).splitlines()

    def row(self, task_id):
        return next(row for row in self.read()[0]["tasks"] if row["task_id"] == task_id)

    def line(self, task_id):
        return next(line for line in self.read()[1] if line.startswith(f"  {task_id} "))


@pytest.fixture
def goal(estate, github):  # noqa: F811
    here = Goal(*estate)
    here.github = github
    return here


def test_a_goal_names_each_task_who_has_it_and_its_pull_request_and_begins_with_what_waits_for_a_person(goal):
    goal.github.pulls.update({_PULL + "39": MERGED, _PULL + "41": OPEN})
    phone = goal.task("Check it on a phone", goal.id)
    text, given = goal.give("Write the text")
    goal.report(given, tasks.complete, pr_url=_PULL + "39")
    prices, given = goal.give("New prices", "other")
    goal.report(given, bot="other", pr_url=_PULL + "41")
    load, given = goal.give("Faster first load")
    tasks.block(goal.as_bot("worker"), str(uuid4()), given, ReportPayload("blocked", reason="Needs the lead."))
    photos, _ = goal.give("New photos")
    goal.ask(photos)

    found, lines = goal.read()
    question = found["tasks"][0]["waits_for_person"][0]["question_id"]
    assert lines[:12] == [
        f"{goal.id} — Win back the tees page",
        "1 of 5 tasks ended",
        "waits for a person: 1",
        f"  {photos} New photos | worker, active | no pull request | question {question}: Which photo goes first?",
        "in work: 2",
        f"  {prices} New prices | other, active | {_PULL}41 open",
        f"  {load} Faster first load | worker, blocked | no pull request",
        "queued: 1",
        f"  {phone} Check it on a phone | nobody",
        "ended: 1",
        f"  {text} Write the text | completed by worker | {_PULL}39 merged",
        "  status:   active"]
    assert found["counts"] == {"tasks": 5, "waiting": 1, "in_work": 2, "queued": 1, "unresolved": 0, "ended": 1}
    assert found["left_out"] == 0
    row = next(row for row in found["tasks"] if row["task_id"] == text)
    assert row.pop("ended_at") and row == {
        "task_id": text, "title": "Write the text", "group": "ended", "state": "completed", "holder_alias": None,
        "since": None, "ended_by_alias": "bot:example/worker", "waits_for_person": [], "requests_unread": False,
        "pull_requests": [{"url": _PULL + "39", "state": "merged"}], "merges": [], "reports_unread": 0}


def test_what_waits_for_a_person_is_what_the_other_reads_say_and_nothing_a_worker_waits_for(goal):
    asked, _ = goal.give("Asks twice and for a merge")
    goal.ask(asked)
    wanted = goal.request(asked)
    ended, given = goal.give("Asked and ended")
    goal.request(ended)
    goal.report(given, tasks.complete)
    moved, given = goal.give("Asked and handed on")
    goal.request(moved)
    tasks.reassign(goal.ctx, str(uuid4()), moved, bot_id="other", reason="Too much at once.")
    answered, _ = goal.give("Its request has an answer")
    goal.decline(goal.request(answered))
    blocked, given = goal.give("Waits for its lead")
    tasks.block(goal.as_bot("worker"), str(uuid4()), given, ReportPayload("blocked", reason="Which colour?"))

    found, lines = goal.read()
    waits = [(row["task_id"], one["kind"], one.get("question_id") or one["permission_id"])
             for row in found["tasks"] for one in row["waits_for_person"]]
    listed = view._fetch_waiting(goal.conn, "example", root=goal.ctx.root)["waiting"]
    assert sorted(waits) == sorted((row["task_id"], row["kind"], row.get("event_id") or row["permission_id"])
                                   for row in listed)
    assert [row["task_id"] for row in found["tasks"] if row["group"] == "waiting"] == [asked]
    assert f" | asks to merge {wanted}: {_PULL}12" in goal.line(asked) and "waits for a person: 1" in lines


def test_a_goal_that_waits_for_a_person_says_so_in_the_words_of_the_brief(goal):
    goal.give("Goes on")
    for actor, says in (("human:owner", True), ("bot:example/other", False)):
        ws.apply(goal.ctx, "block", {"id": goal.id, "note": "Which of the two shops?", "on": actor},
                 request_id=str(uuid4()))
        (entry, _), (_, lines) = goal.look(), goal.read()
        (brief,) = blocked_waits({goal.id: entry}, 0)
        assert (brief["waiting_on"], brief["note"]) == (actor, "Which of the two shops?")
        assert (lines[1] == f"the goal waits for {actor}: {brief['note']}") == says
        ws.apply(goal.ctx, "unblock", {"id": goal.id, "note": "Go on."}, request_id=str(uuid4()))


def test_only_the_newest_ended_tasks_are_shown_and_the_last_line_counts_the_others(goal):
    ended, still = [], goal.task("Still open", goal.id)
    for number in range(12):
        task_id, given = goal.give(f"Part {number}")
        goal.report(given, tasks.complete)
        ended.append(task_id)
    found, lines = goal.read()
    assert [row["task_id"] for row in found["tasks"]] == [still, *ended[:1:-1]] and found["left_out"] == 2
    assert found["counts"]["ended"] == 12 and "ended: 12" in lines
    assert lines[-1] == f"10 of 12 ended tasks shown. All: claudlobby workstream show {goal.id} --all"
    found, lines = goal.read(every=True)
    assert [row["task_id"] for row in found["tasks"]] == [still, *ended[::-1]] and found["left_out"] == 0
    assert not any("--all" in line for line in lines)


def test_without_an_answer_from_github_nobody_reads_that_it_is_not_merged(goal):
    task_id, given = goal.give("New prices")
    goal.report(given, pr_url=_PULL + "41")
    goal.github.outage = OSError("no network")
    assert goal.line(task_id).endswith(f" | {_PULL}41 unknown")
    lines = goal.read()[1]
    assert '"unknown": GitHub did not say within 10 seconds whether it is merged' in lines
    assert not any("not merged" in line for line in lines)
    goal.github.outage, goal.github.pulls = None, {_PULL + "41": OPEN}
    assert not any("unknown" in line for line in goal.read()[1])


def test_a_project_kept_on_one_computer_has_its_merge_named(goal, estate, shop, tmp_path):  # noqa: F811
    bare, work = shop
    commit = _commit(work, "task/two", "page.txt", "two")
    done = _merged(estate, bare, tmp_path, commit)
    found, lines = goal.read("ws_" + done.task_id[3:])
    assert found["tasks"][0]["merges"] == [{"project": "shop", "branch": "task/two", "commit": commit}]
    assert lines[3] == (f"  {done.task_id} Add the shop page | worker, assigned"
                        f" | merged into main of shop: task/two at {commit[:12]}")
    assert goal.github.asked == []
    # The merge has a record of its own: it is named also when the request for it can't be read.
    goal.conn.execute("DROP TRIGGER IF EXISTS events_no_update")
    goal.conn.execute("UPDATE events SET detail='{' WHERE source_ref LIKE 'permission:%' "
                      "AND event<>'permission_requested'")
    goal.conn.commit()
    (row,) = goal.read("ws_" + done.task_id[3:])[0]["tasks"]
    assert row["requests_unread"]
    assert [merge["commit"] for merge in row["merges"]] == [commit]


def test_a_team_that_keeps_no_texts_still_gets_titles_people_and_pull_requests(goal):
    (goal.ctx.root / "state/plane/capture.json").write_text('{"*": "metadata"}')
    goal.github.pulls[_PULL + "41"] = OPEN
    task_id, given = goal.give("New prices")
    goal.report(given, pr_url=_PULL + "41")
    goal.ask(task_id)
    question = goal.row(task_id)["waits_for_person"][0]
    assert question["question"] is None
    assert goal.line(task_id) == (f"  {task_id} New prices | worker, active | {_PULL}41 open"
                                  f" | question {question['question_id']}: (its words are not on record)")


def test_what_cannot_be_read_gets_a_plain_word_and_the_rest_still_shows(goal):
    assert goal.read()[1][1] == "no tasks yet"
    fine = goal.task("Check it on a phone", goal.id)
    untitled = goal.task("To be blank", goal.id)
    broken, given = goal.give("Its report is damaged")
    goal.report(given, pr_url=_PULL + "41")
    asked, _ = goal.give("The answer to its request is damaged")
    request = goal.request(asked)
    goal.decline(request)
    twice, _ = goal.give("Two hold it")
    conn = goal.conn
    for table in ("events", "work_items"):
        conn.execute(f"DROP TRIGGER IF EXISTS {table}_no_update")
    conn.execute("UPDATE events SET detail='{' WHERE work_item_id=? AND source_ref LIKE 'report:%'", (broken,))
    conn.execute("UPDATE events SET detail='{' WHERE source_ref=? AND event<>'permission_requested'",
                 ("permission:" + request,))
    conn.execute("UPDATE work_items SET title='' WHERE work_item_id=?", (untitled,))
    _assignment(conn, "asg_" + "f" * 32, twice, fleet_uid=goal.ctx.fleet_uid)  # nothing says which one holds it
    conn.commit()
    lines = goal.read()[1]
    assert (f"  {broken} Its report is damaged | worker, active"
            " | a report can't be read, so a pull request may be missing") in lines
    assert (f"  {asked} The answer to its request is damaged | worker, active | no pull request"
            " | not every request for a yes can be read") in lines
    assert f"  {untitled} (no title) | nobody" in lines and f"  {fine} Check it on a phone | nobody" in lines
    assert lines[lines.index("unresolved: 1") + 1] == f"  {twice} Two hold it | its record doesn't add up"


def test_words_and_addresses_are_shown_as_recorded_with_control_characters_written_out(goal):
    task_id, given = goal.give("Red \x1b[31m tees\nand more " + "x" * 200)
    goal.report(given, pr_url="https://example.invalid/pull/7?\u202eab")
    goal.ask(task_id, "Now?\x1b[2J" + "y" * 400)
    line = goal.line(task_id)
    title, holder, pull, question = line.split(" | ")
    assert title.startswith(f"  {task_id} Red \\u001b[31m tees\\nand more xxx") and title.endswith("…")
    assert (holder, pull) == ("worker, active", "https://example.invalid/pull/7?\\u202eab unknown")
    assert "Now?\\u001b[2Jyyy" in question and question.endswith("…") and len(line) < 500
    row = goal.row(task_id)
    assert row["title"].startswith("Red \x1b[31m tees\nand more") and len(row["title"]) == 100
    assert row["pull_requests"][0]["url"] == "https://example.invalid/pull/7?\u202eab"
    entry = {**goal.look()[0], "title": "A\x1b[2Jgoal " + "z" * 90, "next": "Then\nthis"}
    listed = format_list({goal.id: entry}).splitlines()
    assert len(listed) == 3 and "A\\u001b[2Jgoal zzz" in listed[2] and "…" in listed[2]
    assert listed[2].endswith("Then\\nthis")
    assert "\x1b" not in format_show(entry, goal.read()[0])


def test_the_command_adds_tasks_beside_the_old_fields_and_the_list_shows_titles(readers, github, capsys):  # noqa: F811
    root, _ = readers
    opened = _call(capsys, root, "workstream", "open", "Win back the tees page",
                   "--request-id", str(uuid4()))["data"]["workstream_ids"][0]
    task_id = _call(capsys, root, "task", "admit", "--title", "New photos", "--workstream", opened,
                    "--request-id", str(uuid4()))["data"]["task_id"]
    shown = _call(capsys, root, "workstream", "show", opened)["data"]
    assert shown["workstream"] == _call(capsys, root, "workstream", "list")["data"]["workstreams"][opened]
    assert (shown["workstream"]["task_ids"], shown["workstream"]["refs"]) == ([task_id], {"issues": [], "prs": []})
    (row,) = shown["tasks"]
    assert (row["task_id"], row["title"], row["group"]) == (task_id, "New photos", "queued")
    assert (shown["counts"]["tasks"], shown["left_out"]) == (1, 0)
    assert _call(capsys, root, "workstream", "show", opened, "--all")["data"]["tasks"] == shown["tasks"]
    assert _text(capsys, root, "workstream", "show", opened)[:4] == [
        f"{opened} — Win back the tees page", "0 of 1 tasks ended", "queued: 1", f"  {task_id} New photos | nobody"]
    header, _, *rows = _text(capsys, root, "workstream", "list")
    assert header.split() == ["ID", "STATUS", "OWNER", "LEASE", "TITLE", "NEXT"]
    assert any(row.startswith(opened) and "Win back the tees page" in row for row in rows)
    assert github.asked == []
