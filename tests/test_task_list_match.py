"""``task list --match WORDS``: the tasks whose texts hold every word, newest task first (made-up records only)."""

import base64
import json
import sqlite3
from uuid import uuid4

import pytest

from claudlobby import operation_context
from claudlobby.__main__ import main
from claudlobby.activation_identity import read_current_identity_bindings
from claudlobby.plane.db import db_file
from tests.test_releases import installed  # noqa: F401 — dependency of cold
from tests.test_task_read_cli import _call, active, cold, tmp_path  # noqa: F401 — an activated made-up team
from tests.test_task_state import _assignment, _event, _insert, _task


@pytest.fixture
def team(active):  # noqa: F811 — pytest fixture parameter
    root, host = active
    bindings = read_current_identity_bindings(root, "example", package=host.package)
    return root, bindings["fleet_uid"], bindings["bots"]["worker"]


class Record:
    """A made-up record, written straight into the store, each task newer than the one before."""

    def __init__(self, team):
        self.root, self.fleet, self.worker = team
        self.conn = sqlite3.connect(db_file(self.root))

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, *failure):
        self.conn.__exit__(*failure)
        self.conn.close()

    def task(self, name, title="Plain title", body="Plain request"):
        _task(self.conn, f"wi_{name}", fleet_uid=self.fleet)
        self.conn.execute("UPDATE work_items SET title=?, body=? WHERE work_item_id=?", (title, body, f"wi_{name}"))
        _assignment(self.conn, f"asg_{name}", f"wi_{name}", fleet_uid=self.fleet)
        self.conn.execute("UPDATE assignments SET assignee_uid=? WHERE assignment_id=?", (self.worker, f"asg_{name}"))

    def event(self, name, event, day="2026-09-01", **detail):
        report = {"source_ref": f"report:{name}-{event}-{day}"} if "summary" in detail else {}
        event_id = _event(self.conn, f"wi_{name}", f"asg_{name}", event, fleet_uid=self.fleet, actor_uid=self.worker,
                          detail=json.dumps(detail), **report)
        self.conn.execute("UPDATE events SET occurred_at=?, ingested_at=? WHERE event_id=?",
                          (f"{day}T12:00:00+00:00", f"{day}T12:00:01+00:00", event_id))


NOT_SEARCHED = ("Answers to questions, comments, delivered instructions, and the reasons of a move or a permission, "
                "are not searched.")


def _found(capsys, root, *words):
    data = _call(capsys, root, "task", "list", *words)["data"]
    return {item["task_id"][3:]: [place["in"] for place in item["matched_in"]] for item in data["items"]}


def _plain(capsys, root, *words, expected=0):
    assert main(["--root", str(root), "task", "list", *words]) == expected
    return capsys.readouterr().out.splitlines()


def test_each_searched_text_is_found_newest_task_first_and_its_place_is_named(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.task("title", title="The zebra queue")
        record.task("request", body="Decide about the zebra.")
        record.task("report")
        record.event("report", "completed", day="2026-09-05", summary="We kept the zebra.")
        record.task("question")
        record.event("question", "escalated", day="2026-09-06", question="Keep the zebra?", by="someone")
        record.task("reason")
        record.event("reason", "cancelled", day="2026-09-07", reason="No zebra after all.")
        record.task("answer")  # a person's answer is not among the task's own events
        _insert(record.conn, "events", kind="system", event="question_answered", fleet_uid=record.fleet,
                detail=json.dumps({"text": "zebra"}), source_ref="question:wi_answer")
    assert list(_found(capsys, root, "--match", "zebra").items()) == [
        ("reason", ["reason"]), ("question", ["question"]), ("report", ["report"]), ("request", ["request"]),
        ("title", ["title"])]
    lines = _plain(capsys, root, "--match", "zebra")
    assert [line.split("\t")[0] for line in lines[:5]] == [
        "wi_reason", "wi_question", "wi_report", "wi_request", "wi_title"]
    assert [line.split("\t")[-1] for line in lines[:5]] == [
        "in a reason, 2026-09-07", "in a question, 2026-09-06", "in a report, 2026-09-05", "in the request",
        "in the title"]
    assert lines[5:] == [
        f"Searched 6 tasks in every state: titles, requests, reports, questions and reasons. {NOT_SEARCHED}"]
    assert "zebra" not in "\n".join(line for line in lines if "in the title" not in line)


def test_every_word_must_be_in_the_task_in_any_order_case_and_spelling_of_a_letter(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.task("split", title="Über the caf\u00e9")
        record.event("split", "completed", summary="Imports moved.")
        record.task("one", title="Über only")
    for words in ("IMPORTS über", "ÜBER imports", "cafe\u0301 imports", "u\u0308ber CAF\u00c9 import"):
        assert list(_found(capsys, root, "--match", words)) == ["split"], words
    assert _found(capsys, root, "--match", "cafe imports") == {}
    assert _found(capsys, root, "--match", "über")["split"] == ["title"]


@pytest.mark.parametrize("word", ["100%", "a_c", "a*c", "a.c", "it's", 'say "no"', "[x]", "\\d"])
def test_a_character_that_means_something_to_a_pattern_is_only_a_character(team, capsys, word):
    root = team[0]
    with Record(team) as record:
        record.task("exact", title=f"Holds {word} as typed")
        record.task("near", title="Holds 100 abc aXc its say no x d")
    assert list(_found(capsys, root, "--match", word)) == ["exact"]


def test_nothing_found_says_what_was_searched_and_never_repeats_the_words(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.task("one")
    assert _plain(capsys, root, "--match", "xylophone") == [
        "No task holds all the words of --match.",
        f"Searched 1 task in every state: titles, requests, reports, questions and reasons. {NOT_SEARCHED}"]
    data = _call(capsys, root, "task", "list", "--match", "xylophone")["data"]
    assert (data["items"], data["searched_tasks"], data["next_cursor"]) == ([], 1, None)
    assert "xylophone" not in json.dumps(data)


def test_state_bot_limit_and_cursor_work_and_a_cursor_belongs_to_its_words(team, capsys):
    root = team[0]
    with Record(team) as record:
        for name in ("a", "b", "c"):
            record.task(name, title=f"zebra {name}")
        record.event("a", "completed", summary="Done.")
    assert list(_found(capsys, root, "--match", "zebra", "--state", "completed")) == ["a"]
    assert list(_found(capsys, root, "--match", "zebra", "--state", "open")) == ["c", "b"]
    assert list(_found(capsys, root, "--match", "zebra", "--bot", "worker")) == ["c", "b", "a"]
    first = _call(capsys, root, "task", "list", "--match", "zebra", "--limit", "2")["data"]
    assert [item["task_id"] for item in first["items"]] == ["wi_c", "wi_b"] and first["searched_tasks"] == 3
    token = first["next_cursor"]
    assert "zebra" not in base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    assert list(_found(capsys, root, "--match", "zebra", "--limit", "2", "--cursor", token)) == ["a"]
    said = _plain(capsys, root, "--match", "zebra", "--limit", "2")
    assert said[-2] == ("This page covers part of the 3 tasks in every state: titles, requests, reports, "
                        f"questions and reasons. {NOT_SEARCHED} The list goes on.")
    assert said[-1] == f"next_cursor: {token}"
    last = _plain(capsys, root, "--match", "zebra", "--limit", "2", "--cursor", token)[-1]
    assert last.startswith("This page covers part of the 3 tasks in every state: ") and "goes on" not in last
    narrowed = _plain(capsys, root, "--match", "zebra", "--bot", "worker", "--limit", "2")
    assert narrowed[-2].startswith("This page covers part of the 3 tasks that match --bot worker: ")
    assert _plain(capsys, root, "--match", "zebra", "--limit", "3")[-1].startswith("Searched 3 tasks in every state: ")
    for words in (("--match", "zebra a"), ()):
        error = _call(capsys, root, "task", "list", *words, "--limit", "2", "--cursor", token, expected=2)["error"]
        assert "cursor" in error["message"]
    error = _call(capsys, root, "task", "list", "--match", "zebra", "--limit", "51", expected=2)["error"]
    assert error["message"] == "with --match, --limit is 1 to 50"


def test_what_it_does_not_take_is_refused_in_one_sentence_without_saying_the_words_back(team, capsys):
    root = team[0]
    for extra, message in ((("--since", "7d"), "--match and --since can't be used together"),
                           (("--merged",), "--match and --merged can't be used together")):
        error = _call(capsys, root, "task", "list", "--match", "xylophone", *extra, expected=2)["error"]
        assert (error["code"], error["message"]) == ("invalid_argument", message)
    for empty in ("", "  "):
        error = _call(capsys, root, "task", "list", "--match", empty, expected=2)["error"]
        assert error["message"] == "--match needs at least one word"


def test_as_of_searches_the_texts_as_they_stood(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:00+00:00'")
        record.task("later")
        record.event("later", "completed", day="2026-09-05", summary="The zebra.")
        record.conn.execute("UPDATE ingest_ledger SET ingested_at='2026-09-01T00:00:00+00:00'")
    assert list(_found(capsys, root, "--match", "zebra")) == ["later"]
    assert _found(capsys, root, "--match", "zebra", "--as-of", "2026-09-03T00:00:00+00:00") == {}


def test_a_text_the_record_does_not_keep_is_said(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.task("unkept", title="zebra")
        _event(record.conn, "wi_unkept", "asg_unkept", "completed", fleet_uid=record.fleet, source_ref="report:x",
               detail=json.dumps({}))
    said = "1 task that this page searched has a text that the record does not keep, which can't be searched."
    for words in ("zebra", "xylophone"):
        assert said in _plain(capsys, root, "--match", words)


def test_texts_not_kept_are_counted_over_what_the_page_searched_listed_or_not(team, capsys):
    root = team[0]
    with Record(team) as record:
        for name in ("a", "b"):
            record.task(name, title=f"zebra {name}")
        record.task("unkept")  # the newest task, without the word
        _event(record.conn, "wi_unkept", "asg_unkept", "completed", fleet_uid=record.fleet, source_ref="report:x",
               detail=json.dumps({}))
    said = "1 task that this page searched has a text that the record does not keep, which can't be searched."
    assert said in _plain(capsys, root, "--match", "zebra")
    first = _call(capsys, root, "task", "list", "--match", "zebra", "--limit", "1")["data"]
    assert (first["unkept_tasks"], first["searched_tasks"]) == (1, 3)
    later = ("--match", "zebra", "--limit", "1", "--cursor", first["next_cursor"])
    data = _call(capsys, root, "task", "list", *later)["data"]
    assert (data["unkept_tasks"], data["searched_tasks"]) == (0, 3)
    assert said not in _plain(capsys, root, *later)


def test_a_persons_comment_on_a_task_is_not_searched(team, monkeypatch, capsys):
    from tests.test_plane_owner_feedback import receiver

    root = team[0]
    monkeypatch.setattr(operation_context, "_local_operator_alias", lambda: "human:reviewer")
    receiver(monkeypatch)

    def write(*words):
        assert main(["--root", str(root), "--json", "task", *words, "--request-id", str(uuid4())]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    task_id = write("admit", "--title", "Plain title")["task_id"]
    said = write("feedback", task_id, "--actor", "human:reviewer", "--expected-assignment", "none", "--text",
                 "Keep the zebra.")
    assert said["recording"] == "committed"
    assert _found(capsys, root, "--match", "zebra") == {}
    assert list(_found(capsys, root, "--match", "plain")) == [task_id[3:]]


def test_without_match_the_list_is_as_before(team, capsys):
    root = team[0]
    with Record(team) as record:
        record.task("open", title="zebra")
        record.task("done", title="zebra")
        record.event("done", "completed", summary="Done.")
    data = _call(capsys, root, "task", "list")["data"]
    assert [item["task_id"] for item in data["items"]] == ["wi_open"]
    assert "searched_tasks" not in data and "matched_in" not in data["items"][0]
    assert [line.split("\t")[0] for line in _plain(capsys, root)] == ["wi_open"]


def test_the_help_says_what_is_searched(capsys):
    with pytest.raises(SystemExit):
        main(["task", "list", "--help"])
    words = " ".join(capsys.readouterr().out.split())
    assert NOT_SEARCHED[:-1] in words and "newest task first" in words
