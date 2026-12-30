"""`workstream open --plan DIR`: a plan's folder becomes the team's goal and one task per slice.

The caller sees the goal and the slices first. A yes at a terminal, or a second call that names what was shown, records
them: goal and tasks in one batch, under one request ID.
"""
from io import StringIO
import json
import re
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import goal_tasks, workstream_operations as ws
from claudlobby.__main__ import main
from claudlobby.plane import emit_api
from claudlobby.plane.db import db_file
from claudlobby.workstreams import format_list
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401 — activation, short root
from tests.test_plan_folder import document, folder
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_move_cli import readers  # noqa: F401 — the test tree's readers
from tests.test_task_operations import estate  # noqa: F401 — private real-Plane fixture
from tests.test_task_write_cli import _call, active  # noqa: F401 — the installed-release CLI fixture

TITLES = ["Slice 1 of 3: Read the folder", "Slice 2 of 3, after 1: Show the hits",
          "Slice 3 of 3, after 1, 2: Write the guide"]
SHOWN = ["The plan search, 3 slices, in the form that /claudna:forge writes (clauDNA 0.42.0)", "Goal: Search by words",
         "1. Read the folder: 20 lines, waits for nothing", "2. Show the hits: 20 lines, waits for 1",
         "3. Write the guide: 20 lines, waits for 1, 2",
         "Each task's request is its slice's whole text, which isn't shown here.",
         "Nothing is assigned, delivered or started by this."]


class Terminal(StringIO):
    """A person's terminal, with what they type."""

    def isatty(self):
        return True


@pytest.fixture
def plan(tmp_path):  # noqa: F811 — pytest fixture parameter
    return folder(tmp_path)


def _tasks(root):
    with sqlite3.connect(db_file(root)) as conn:
        return conn.execute("SELECT work_item_id, title, body, repo, project_key, workstream_id FROM work_items"
                            " ORDER BY ingest_seq").fetchall()


def _recorded(root):
    """What a plan's opening could touch: how many rows each table has, and the events by name."""
    with sqlite3.connect(db_file(root)) as conn:
        return {**{table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                   for table in ("workstreams", "work_items", "assignments", "communications")},
                "events": [row[0] for row in conn.execute("SELECT event FROM events ORDER BY ingest_seq")]}


def _with_the_plan(before):
    """The record once a plan with three slices is in it. The one event isn't the plan's: a person's first command that
    records anything leaves it, whichever command that is."""
    return {**before, "workstreams": before["workstreams"] + 1, "work_items": before["work_items"] + 3,
            "events": [*before["events"], "operator_first_seen"]}


def _refused(capsys, root, *argv, code="invalid_argument", expected=2):
    error = _call(capsys, root, "workstream", "open", *argv, expected=expected)["error"]
    assert error["code"] == code
    return error["message"]


def _shown(capsys, root, plan, *extra):
    return _call(capsys, root, "workstream", "open", "--plan", str(plan), *extra)["data"]


def test_the_first_call_shows_the_plan_and_records_nothing(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before = _recorded(root)
    data = _shown(capsys, root, plan)
    assert (data["mode"], data["recording"], data["goal"], data["given"], data["texts_kept"]) == (
        "preview", "not_attempted", "Search by words", {}, True)
    assert [(one["slice"], one["title"], one["lines"], one["waits_for"], one["words"]) for one in data["tasks"]] == [
        (1, "Read the folder", 20, [], None), (2, "Show the hits", 20, [1], None),
        (3, "Write the guide", 20, [1, 2], None)]
    assert re.fullmatch(r"[0-9a-f]{12}", data["as_shown"])
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        *SHOWN, "Nothing is recorded yet. If this is right, run the same command again with --as-shown "
        f"{data['as_shown']} --request-id UUID"]
    assert _recorded(root) == before


def test_the_second_call_records_it_and_the_same_call_again_adds_nothing(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before, request_id = _recorded(root), str(uuid4())
    argv = ("workstream", "open", "--plan", str(plan), "--as-shown", _shown(capsys, root, plan)["as_shown"],
            "--request-id", request_id)
    data = _call(capsys, root, *argv)["data"]
    assert (data["mode"], data["recording"], data["replayed"], data["workstream_ids"]) == (
        "recorded", "committed", False, ["ws-search-by-words"])
    rows = _tasks(root)
    assert [row[1] for row in rows] == TITLES == [one["title"] for one in data["tasks"]]
    assert [row[0] for row in rows] == [one["task_id"] for one in data["tasks"]]
    assert [row[2].split("\n\n", 1)[1] for row in rows] == [
        (plan / name).read_text() for name in ("01_read.md", "02_show.md", "03_guide.md")]
    assert {row[5] for row in rows} == {"ws-search-by-words"}
    after = _recorded(root)
    assert after == _with_the_plan(before)
    stage, = _call(capsys, root, "request", "show", request_id)["data"]["request"]["stages"]
    assert [fact["family"] for fact in stage["expected_facts"]] == ["workstream", *["work_item"] * 3]
    goal = _call(capsys, root, "workstream", "show", "ws-search-by-words")["data"]
    assert [one["title"] for one in goal["tasks"]] == TITLES

    assert main(["--root", str(root), *argv]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "On record already, and nothing was added: the goal ws-search-by-words with all 3 tasks.",
        *(f"{row[0]} {row[1]}" for row in rows), "Nobody has them yet: task assign gives one to a bot."]
    assert _recorded(root) == after


@pytest.mark.parametrize("others, line", [
    (["RUN_LOG.md"], "Not read, because it is neither the overview (00_….md) nor a slice (01_….md): RUN_LOG.md"),
    (["INDEX.md", "NOTES\x1b.md"], "Not read, because they are neither the overview (00_….md) nor slices (01_….md): "
     r"INDEX.md, NOTES\u001b.md")])
def test_other_documents_are_named_and_left_out(readers, plan, capsys, monkeypatch, others, line):  # noqa: F811
    root, _ = readers
    alone = _shown(capsys, root, plan)
    for name in others:
        (plan / name).write_text("# Words of its own\n")
    data = _shown(capsys, root, plan)
    assert (alone["not_read"], data["not_read"], data["tasks"]) == ([], others, alone["tasks"])
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 0
    assert capsys.readouterr().err.splitlines()[:8] == [*SHOWN[:-1], line, SHOWN[-1]]
    assert [row[1] for row in _tasks(root)] == TITLES


def test_a_document_that_turns_up_after_the_look_is_refused(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before, shown = _recorded(root), _shown(capsys, root, plan)["as_shown"]
    (plan / "RUN_LOG.md").write_text("# What was done\n")
    assert _refused(capsys, root, "--plan", str(plan), "--request-id", str(uuid4()), "--as-shown", shown,
                    code="conflict", expected=4).startswith("--as-shown does not name what this command would show now")
    assert _recorded(root) == before


def test_only_what_was_shown_is_recorded(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before, shown = _recorded(root), _shown(capsys, root, plan)["as_shown"]
    (plan / "02_show.md").write_text(document("Show the hits", "P1", steps="Another step."))
    argv = ("--plan", str(plan), "--request-id", str(uuid4()), "--as-shown")
    for given in (shown, "yes"):
        assert _refused(capsys, root, *argv, given, code="conflict", expected=4) == (
            "--as-shown does not name what this command would show now, so nothing was recorded. "
            "Look at it again without --as-shown.")
    assert _shown(capsys, root, plan, "--owner", "worker")["as_shown"] != _shown(capsys, root, plan)["as_shown"]
    assert _recorded(root) == before


@pytest.mark.parametrize("answer", ["y\n", "Yes\n"])
def test_a_person_at_a_terminal_is_asked_once(readers, plan, capsys, monkeypatch, answer):  # noqa: F811
    root, _ = readers
    monkeypatch.setattr("sys.stdin", Terminal(answer))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 0
    seen = capsys.readouterr()
    question, repeat = seen.err.split("Open the goal and admit these 3 tasks? [y/N] ")
    assert question.splitlines() == SHOWN
    assert repeat.splitlines()[0] == "Recording. If no result shows, run this. It admits no task twice:"
    assert re.search(rf"workstream open --plan {re.escape(str(plan))} --as-shown [0-9a-f]{{12}} "
                     r"--request-id [0-9a-f-]{36}$", repeat.splitlines()[1])
    rows = _tasks(root)
    assert seen.out.splitlines() == ["Recorded: the goal ws-search-by-words with all 3 tasks.",
                                     *(f"{row[0]} {row[1]}" for row in rows),
                                     "Nobody has them yet: task assign gives one to a bot."]


@pytest.mark.parametrize("answer", ["\n", "n\n", "", "why\n"])
def test_anything_but_yes_records_nothing(readers, plan, capsys, monkeypatch, answer):  # noqa: F811
    root, _ = readers
    before = _recorded(root)
    monkeypatch.setattr("sys.stdin", Terminal(answer))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 4
    assert capsys.readouterr().err.endswith("That was no yes, so nothing was recorded.\n")
    assert _recorded(root) == before


def test_a_dry_run_shows_it_and_asks_nothing(readers, plan, capsys, monkeypatch):  # noqa: F811
    root, _ = readers
    before = _recorded(root)
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan), "--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines()[:-1] == SHOWN
    assert _recorded(root) == before


def test_a_team_that_keeps_no_texts_is_told_before_the_question(readers, plan, capsys, monkeypatch):  # noqa: F811
    root, _ = readers
    (root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
    assert _shown(capsys, root, plan)["texts_kept"] is False
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 0
    assert capsys.readouterr().err.splitlines()[5:7] == [
        "This team's record keeps no texts, so its bots get only the titles from these tasks. "
        "Send each slice's file with its assignment.", SHOWN[-1]]
    assert [(row[1], row[2]) for row in _tasks(root)] == [(title, None) for title in TITLES]


def test_nothing_in_a_plan_chooses_a_bot_a_repository_or_a_deadline(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    first = plan / "01_read.md"
    first.write_text(first.read_text().replace(
        "owner: forge", "owner: worker\nassignee: worker\nrepos: elsewhere/place\nexpected_by: 2030-01-01T00:00:00Z"))
    before = _recorded(root)
    _call(capsys, root, "workstream", "open", "--plan", str(plan), "--as-shown", _shown(capsys, root, plan)["as_shown"],
          "--request-id", str(uuid4()))
    assert [row[3:5] for row in _tasks(root)] == [(None, None)] * 3
    assert _recorded(root) == _with_the_plan(before)
    assert _call(capsys, root, "workstream", "list")["data"]["workstreams"]["ws-search-by-words"]["owner_bot"] is None


def test_a_plan_with_faults_is_refused_with_every_one(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before = _recorded(root)
    (plan / "01_read.md").write_text(document("", "P9"))
    assert _refused(capsys, root, "--plan", str(plan)).splitlines() == [
        "search is not a plan in the form that /claudna:forge writes (clauDNA 0.42.0). Nothing was recorded.",
        "- 01_read.md: its header has no title", "- 01_read.md: it waits for slice 9, and the plan has no slice 9"]
    assert _recorded(root) == before


def test_long_titles_and_words_are_cut_where_they_are_shown_only(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    (plan / "03_guide.md").write_text(document("T" * 150, "P1, and the words " + "w" * 200))
    (plan / "00_OVERVIEW.md").write_text(document("G" * 120))
    data = _shown(capsys, root, plan)
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (lines[1], lines[4]) == (f"Goal: {'G' * 99}…", f"3. {'T' * 99}…: 20 lines, waits for 1, "
                                    f"in its words: P1, and the words {'w' * 141}…")
    assert (data["goal"], data["tasks"][2]["title"]) == ("G" * 120, "T" * 150)


def test_a_title_is_cut_before_its_control_characters_are_written_out(readers, plan, capsys, monkeypatch):  # noqa: F811
    """The record has the whole title, written out. Only a line on the screen is cut."""
    root, _ = readers
    before_the_cut = 98 - len("Slice 2 of 3, after 1: ")
    (plan / "00_OVERVIEW.md").write_text(document("G" * 98 + r"\e" + "g" * 20))
    (plan / "01_read.md").write_text(document("T" * 98 + r"\e" + "t" * 20))
    (plan / "02_show.md").write_text(document("S" * before_the_cut + r"\e" + "s" * 20, "P1"))
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan), "--id", "ws-one"]) == 0
    seen, rows = capsys.readouterr(), _tasks(root)
    assert seen.err.splitlines()[1] == "Goal: " + "G" * 98 + r"\u001b…"
    assert seen.err.splitlines()[3] == "1. " + "T" * 98 + r"\u001b…: 20 lines, waits for nothing"
    assert seen.out.splitlines()[2] == (
        f"{rows[1][0]} Slice 2 of 3, after 1: " + "S" * before_the_cut + r"\u001b…")
    assert rows[1][1] == "Slice 2 of 3, after 1: " + "S" * before_the_cut + r"\u001b" + "s" * 20
    with sqlite3.connect(db_file(root)) as conn:
        goal, = conn.execute("SELECT title FROM workstreams WHERE workstream_id = 'ws-one'").fetchone()
    assert goal == "G" * 98 + r"\u001b" + "g" * 20


def test_the_json_answer_writes_the_control_characters_of_a_title_out_too(readers, plan, capsys):  # noqa: F811
    (plan / "00_OVERVIEW.md").write_text(document(r"The\egoal"))
    (plan / "01_read.md").write_text(document(r"The\eslice"))
    data = _shown(capsys, readers[0], plan)
    assert (data["goal"], data["tasks"][0]["title"]) == (r"The\u001bgoal", r"The\u001bslice")


def test_what_the_call_gives_beside_the_plan_is_shown_too(readers, plan, capsys, monkeypatch):  # noqa: F811
    root, _ = readers
    given = ("--owner", "worker", "--next", "Show it", "--id", "ws-search")
    assert _shown(capsys, root, plan, *given)["given"] == {"owner": "worker", "next": "Show it", "id": "ws-search"}
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert main(["--root", str(root), "workstream", "open", "--plan", str(plan), *given]) == 0
    lines = capsys.readouterr().err.splitlines()
    assert lines[:8] == [*SHOWN[:2], "This call gives: --owner worker --next 'Show it' --id ws-search", *SHOWN[2:]]
    assert " --owner worker --next 'Show it' --id ws-search --as-shown " in lines[-1]


def test_the_options_of_a_plan_and_of_a_title_stay_apart(readers, plan, capsys):  # noqa: F811
    root, _ = readers
    before, one = _recorded(root), str(uuid4())
    for argv, message in (
            (("A goal", "--plan", str(plan)), "TITLE and --plan do not go together: the plan names the goal"),
            (("A goal", "--repo", "owner/shop", "--request-id", one), "--repo and --as-shown go with --plan"),
            (("A goal", "--as-shown", "x", "--request-id", one), "--repo and --as-shown go with --plan"),
            (("--plan", str(plan), "--as-shown", "x"), "invalid argument: --request-id is missing"),
            (("A goal",), "invalid argument: --request-id is missing"),
            (("--request-id", one), "invalid argument: TITLE is missing"),
            ((), "invalid argument: TITLE and --request-id are missing"),
            (("--plan", str(plan), "--project", "absent"), "project is not declared in the selected fleet")):
        assert _refused(capsys, root, *argv) == message
    assert _recorded(root) == before


def test_a_worker_neither_sees_nor_opens_a_plan(readers, plan, monkeypatch, capsys):  # noqa: F811
    root, release = readers
    for key, value in {"CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(root), "FLEET_NAME": "example",
                       "CLAUDLOBBY_INSTALLATION": str(release.directory), "BOT_ID": "worker",
                       "BOT_DIR": str(root / "runtime/bots/worker")}.items():
        monkeypatch.setenv(key, value)
    assert _refused(capsys, root, "--plan", str(plan), code="conflict", expected=4) == (
        "generated workstream writer must be the selected manager")


# The operation itself, on a made-up record.

def _open(ctx, request_id, **changed):
    return ws.apply(ctx, "open", {
        "title": "Search by words", "id": None, "project": "shop", "owner": None, "next": None, "repo": "owner/shop",
        "tasks": [{"title": title, "body": title} for title in TITLES], **changed}, request_id=request_id)


def _ids(conn):
    return [row[0] for row in conn.execute("SELECT work_item_id FROM work_items ORDER BY ingest_seq")]


@pytest.mark.parametrize("written", [False, True])
def test_after_a_stop_in_the_middle_the_same_call_adds_what_is_missing(estate, monkeypatch, written):  # noqa: F811
    """The write breaks off before or after it lands: the caller can't tell which, and needn't."""
    ctx, conn = estate
    request_id, real = str(uuid4()), emit_api.emit_batch

    def broken(root, raws, **kwargs):
        if written:
            real(root, raws, **kwargs)
        raise OSError("the power went")

    monkeypatch.setattr(emit_api, "emit_batch", broken)
    with pytest.raises(ws.WorkstreamError, match="unconfirmed"):
        _open(ctx, request_id)
    there = _ids(conn)
    assert len(there) == (3 if written else 0)
    monkeypatch.setattr(emit_api, "emit_batch", real)
    again = _open(ctx, request_id)
    assert (again.replayed, len(again.admitted_task_ids)) == (written, 3)
    assert _ids(conn) == list(again.admitted_task_ids) and _ids(conn)[:len(there)] == there
    assert _open(ctx, request_id).admitted_task_ids == again.admitted_task_ids
    assert (len(_ids(conn)), conn.execute("SELECT count(*) FROM workstreams").fetchone()[0]) == (3, 1)


def test_another_text_under_a_used_request_is_refused(estate):  # noqa: F811
    ctx, conn = estate
    request_id = str(uuid4())
    _open(ctx, request_id)
    with pytest.raises(ws.WorkstreamError, match="different workstream semantics"):
        _open(ctx, request_id, tasks=[{"title": "Slice 1 of 1: Other", "body": "Other"}])
    assert len(_ids(conn)) == 3


def test_a_plans_tasks_keep_to_the_teams_projects_and_repositories(estate):  # noqa: F811
    ctx, conn = estate
    with pytest.raises(ws.WorkstreamError, match="repository does not belong to the declared project"):
        _open(ctx, str(uuid4()), repo="elsewhere/place")
    assert _ids(conn) == [] and conn.execute("SELECT count(*) FROM workstreams").fetchone()[0] == 0
    _open(ctx, str(uuid4()))
    assert {tuple(row) for row in conn.execute("SELECT repo, project_key, created_by_uid FROM work_items")} == {
        ("owner/shop", "shop", ctx.caller.uid)}


# Two reads that show what a plan's goal holds.

def test_the_list_cuts_a_title_before_it_writes_control_characters_out():
    row = {"id": "ws-one", "status": "active", "title": "x" * 58 + "\x1b" + "y" * 20}
    assert "x" * 58 + r"\u001b… " in format_list({"ws-one": row})


def test_a_merge_record_that_names_no_branch_or_commit_is_left_out(monkeypatch):
    whole = {"task_id": "wi_1", "project": "shop", "branch": "feat", "commit": "0" * 40}
    records = [{key: value for key, value in whole.items() if key != gone} for gone in ("branch", "commit", "project")]
    monkeypatch.setattr(goal_tasks, "recorded_merges",
                        lambda conn, root, *, after, wanted: [one for one in [*records, whole] if wanted(one)])
    task = type("Task", (), {"task_id": "wi_1", "ingest_seq": 1})
    assert goal_tasks._merges(None, None, [task]) == {
        "wi_1": [{key: whole[key] for key in ("project", "branch", "commit")}]}
