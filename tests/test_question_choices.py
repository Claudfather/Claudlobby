"""The choices a question offers: how they are asked, kept, shown and taken."""

import json
from uuid import uuid4

import pytest

from claudlobby import task_operations as tasks, task_questions as questions
from claudlobby.plane import question_reads
from claudlobby.request_receipts import ReceiptConflict, semantic_digest
from claudlobby.task_queries import TaskQueryError, list_task_escalations
from claudlobby.task_questions import Choice
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_releases import installed  # noqa: F401
from tests.test_task_operations import estate  # noqa: F401
from tests.test_task_questions import Asked, Desk
from tests.test_task_write_cli import active  # noqa: F401

SHARED, OWN = ["One shared mailbox", "Everybody reads the same inbox."], ["A mailbox each"]
OFFERED = (Choice("One shared mailbox", "Everybody reads the same inbox.", True), Choice("A mailbox each"))


def _detail(asked):
    return json.loads(asked.conn.execute("SELECT detail FROM events WHERE event_id=?", (asked.id,)).fetchone()[0])


# --- what a bot may give -------------------------------------------------------------------------------------

def test_two_to_four_choices_each_a_name_and_perhaps_a_line_one_of_them_recommended():
    assert questions.question_choices([SHARED, OWN], 1) == OFFERED
    assert questions.question_choices([" Yes ", ["No", " Not this week. "]]) == (Choice("Yes"), Choice("No", "Not this week."))
    assert questions.question_choices(None) == questions.question_choices([]) == ()
    assert len(questions.question_choices([[str(number)] for number in range(4)], 4)) == 4


@pytest.mark.parametrize("given, recommended, why", [
    ([["Yes"]], None, "offers 2 to 4 choices, and this one has 1"),
    ([[str(number)] for number in range(5)], None, "offers 2 to 4 choices, and this one has 5"),
    ([["Yes"], ["No"]], 0, "--recommended is the number of one of the 2 choices"),
    ([["Yes"], ["No"]], 3, "--recommended is the number of one of the 2 choices"),
    ([["Yes"], ["No"]], True, "--recommended is the number of one of the 2 choices"),
    ([], 1, "this question has none"),
    ([["Yes", "a line", "one more"], ["No"]], None, "choice 1 takes its name and, if there is one, a single line"),
    ([[], ["No"]], None, "choice 1 takes its name"),
    ([["Yes"], [" "]], None, "the name of choice 2 is empty"),
    ([["Yes"], ["No", ""]], None, "the line of choice 2 is empty"),
    ([["Yes"], [7]], None, "the name of choice 2 is empty"),
    ([["a" * 41], ["No"]], None, "the name of choice 1 is too long: 41 characters, and 40 is the most"),
    ([["Yes", "b" * 121], ["No"]], None, "the line of choice 1 is too long: 121 characters, and 120 is the most"),
    ([["Yes\nor no"], ["No"]], None, "the name of choice 1 has to be one plain line"),
    ([["Yes", "a\tline"], ["No"]], None, "the line of choice 1 has to be one plain line"),
    ([["Yes\x1b[2J"], ["No"]], None, "the name of choice 1 has to be one plain line"),
    ([["Yes\u202e"], ["No"]], None, "the name of choice 1 has to be one plain line"),
    ([["Yes"], ["yes"]], None, "two choices have the same name"),
])
def test_anything_else_is_refused_with_what_to_change(given, recommended, why):
    with pytest.raises(TaskQueryError, match=why):
        questions.question_choices(given, recommended)


def test_the_longest_choices_fit_the_record():
    longest = questions.question_choices([["👩" * 39 + str(number), "👩" * 120] for number in range(4)], 4)
    text = questions.choices_text(longest)
    assert len(text.encode("utf-8")) <= 4096 and questions.read_choices(text) == longest


# --- the record ----------------------------------------------------------------------------------------------

def test_a_question_keeps_its_choices_beside_its_words(estate):  # noqa: F811
    asked = Asked(*estate, choices=OFFERED)
    assert asked.read().choices == OFFERED and asked.read().question == "Open on Sundays?"
    kept = _detail(asked)["choices"]
    assert isinstance(kept, str) and json.loads(kept) == [
        {"name": "One shared mailbox", "line": "Everybody reads the same inbox.", "recommended": True},
        {"name": "A mailbox each"}]
    assert asked.waits() == (True, False)


def test_a_question_without_choices_is_the_record_and_the_request_it_was(estate):  # noqa: F811
    asked = Asked(*estate)
    assert asked.read().choices == () and "choices" not in _detail(asked)
    receipt = json.loads(asked.receipt(asked.request_id).read_text())
    assert receipt["intent"]["semantic_sha256"] == semantic_digest(
        dict(task_id=asked.task.task_id, question="Open on Sundays?", by="bot:example/worker"))


def test_the_same_request_is_the_same_question_only_with_the_same_choices(estate):  # noqa: F811
    asked = Asked(*estate, choices=OFFERED)
    again = tasks.escalate(asked.worker, asked.request_id, asked.task.task_id, question="Open on Sundays?", choices=OFFERED)
    assert again.replayed and len(list_task_escalations(asked.conn, fleet_uid=asked.lead.fleet_uid).items) == 1
    for other in ((), OFFERED[::-1], (OFFERED[0], Choice("A mailbox each", "One for everybody."))):
        with pytest.raises(ReceiptConflict):
            tasks.escalate(asked.worker, asked.request_id, asked.task.task_id, question="Open on Sundays?", choices=other)


def test_only_choices_that_read_back_the_same_are_written(estate):  # noqa: F811
    asked = Asked(*estate)
    for made_up in ((Choice("Yes"),), (Choice("Yes"), Choice("yes")), (Choice("Yes\nor no"), Choice("No")),
                    (Choice("Yes", recommended=True), Choice("No", recommended=True))):
        with pytest.raises(TaskQueryError):
            tasks.escalate(asked.worker, str(uuid4()), asked.task.task_id, question="And on Mondays?", choices=made_up)
    assert len(list_task_escalations(asked.conn, fleet_uid=asked.lead.fleet_uid).items) == 1


def test_a_team_that_keeps_no_words_keeps_no_choices(estate):  # noqa: F811
    (estate[0].root / "state/plane/capture.json").write_text(json.dumps({"*": "metadata"}))
    asked = Asked(*estate, choices=OFFERED)
    found = asked.read()
    assert (found.question, found.choices) == (None, ()) and "choices" not in _detail(asked)
    assert asked.waits() == (True, False)


@pytest.mark.parametrize("kept", ["not json", "{}", "[]", '[{"name": "Yes"}]', '[{"line": "x"}, {"name": "No"}]',
                                  '[{"name": "Yes"}, {"name": "Yes"}]', '[{"name": 1}, {"name": "No"}]', '["Yes", "No"]',
                                  '[{"name": "Yes\\nor no"}, {"name": "No"}]', "[" * 2000, None, 7])
def test_choices_that_cannot_be_read_are_none_and_the_question_still_reads(asked, kept):
    assert questions.read_choices(kept) == ()
    detail = {**_detail(asked), "choices": kept}
    asked.conn.execute("UPDATE events SET detail=? WHERE event_id=?", (json.dumps(detail), asked.id))
    found = asked.read()
    assert (found.question, found.choices, found.state) == ("Open on Sundays?", (), "waiting")


@pytest.fixture
def asked(estate):  # noqa: F811
    return Asked(*estate)


# --- the answer ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("words, took", [
    ("One shared mailbox", "One shared mailbox"),
    ("A mailbox each\nAnd keep the old one for a month.", "A mailbox each"),
    ("A mailbox each \nmore", "A mailbox each"),
    ("Neither: we use the ticket system.", None),
    ("one shared mailbox", None),
    ("One shared mailbox, I think", None),
    ("\nOne shared mailbox", None),
])
def test_an_answer_took_the_choice_that_its_first_line_is(estate, words, took):  # noqa: F811
    asked = Asked(*estate, choices=OFFERED)
    assert questions.chosen(asked.read()) is None
    asked.answer(words)
    assert questions.chosen(asked.read()) == took


def test_nothing_is_chosen_where_no_words_are_kept_or_the_question_was_taken_back(estate):  # noqa: F811
    asked = Asked(*estate, choices=OFFERED)
    asked.answer("One shared mailbox", keep_words=False)
    assert asked.read().state == "answered" and questions.chosen(asked.read()) is None
    other = Asked(*estate, choices=OFFERED)
    other.withdraw(other.worker)
    assert other.read().choices == OFFERED and questions.chosen(other.read()) is None


def test_the_words_of_a_choice_are_its_name_and_what_the_person_added(estate):  # noqa: F811
    found = Asked(*estate, choices=OFFERED).read()
    assert questions.choice_words(found, 1) == "One shared mailbox"
    assert questions.choice_words(found, 2, "From Monday.") == "A mailbox each\nFrom Monday."
    for number in (0, 3, True, "1", None):
        with pytest.raises(TaskQueryError, match="the number of one of this question's 2 choices"):
            questions.choice_words(found, number)
    with pytest.raises(TaskQueryError, match="has no choices"):
        questions.choice_words(Asked(*estate).read(), 1)


# --- the reads -----------------------------------------------------------------------------------------------

SHOWN = [{"name": "One shared mailbox", "line": "Everybody reads the same inbox.", "recommended": True},
         {"name": "A mailbox each", "line": None, "recommended": False}]


def _task(asked, waiting=()):
    return question_reads.task_questions(asked.conn, asked.task.task_id, root=asked.lead.root, fleet="example",
                                         host_uid=asked.lead.host_uid, fleet_uid=asked.lead.fleet_uid, waiting=waiting)


def _room(asked):
    return question_reads.room_answers(asked.conn, root=asked.lead.root, host_uid=asked.lead.host_uid, fleet="example",
                                       fleet_uid=asked.lead.fleet_uid)


def test_every_read_of_a_question_has_its_choices_and_what_the_answer_took(estate):  # noqa: F811
    asked, plain = Asked(*estate, choices=OFFERED), Asked(*estate)
    found = questions.answer_fields(asked.conn, [asked.id, plain.id], set(), root=asked.lead.root)
    assert (found[asked.id]["choices"], found[plain.id]["choices"]) == (SHOWN, None)
    (waits,) = _task(asked, [asked.id])["questions"]
    assert (waits["choices"], waits["answer"]) == (SHOWN, None)
    assert _task(plain, [plain.id])["questions"][0]["choices"] is None
    asked.answer("A mailbox each\nFrom Monday.")
    plain.answer("Yes, until noon.")
    (answered,) = _task(asked)["questions"]
    assert (answered["choices"], answered["answer"]["chosen"], answered["answer"]["text"]) == (
        SHOWN, "A mailbox each", "A mailbox each\nFrom Monday.")
    assert _task(plain)["questions"][0]["answer"]["chosen"] is None
    room = {row["question_id"]: row for row in _room(asked)["answers"]}
    assert (room[asked.id]["choices"], room[asked.id]["answer"]["chosen"]) == (SHOWN, "A mailbox each")
    assert (room[plain.id]["choices"], room[plain.id]["answer"]["chosen"]) == (None, None)
    assert room[asked.id]["asked_at"] == asked.read().asked_at


def test_a_room_keeps_a_question_that_was_taken_back_with_its_choices(estate, monkeypatch):  # noqa: F811
    asked, answered = Asked(*estate, choices=OFFERED), Asked(*estate)
    assert _room(asked)["taken_back"] == []
    asked.withdraw(asked.worker)
    answered.answer("Yes, until noon.")
    room = _room(asked)
    (taken,), (given,) = room["taken_back"], room["answers"]
    assert (taken["question_id"], taken["choices"], taken["by"], taken["question"]) == (
        asked.id, SHOWN, "bot:example/worker", "Open on Sundays?")
    assert "answer" not in taken and given["question_id"] == answered.id and "by" not in given
    assert taken["asked_at"] == asked.read().asked_at and taken["at"] == asked.read().end.at
    # The window is for both together: the newest ends, whatever they were.
    monkeypatch.setattr(question_reads, "SHOWN", 1)
    room = _room(asked)
    assert room["answers_window"] == {"limit": 1, "truncated": True, "unread": False}
    assert [row["question_id"] for row in (*room["answers"], *room["taken_back"])] == [answered.id]


# --- the command ---------------------------------------------------------------------------------------------

@pytest.fixture
def desk(active, monkeypatch, capsys):  # noqa: F811
    desk = Desk(active, monkeypatch, capsys)
    desk.first = desk.id
    desk.bot("task", "escalate", desk.task_id, "--question", "One mailbox or several?", "--choice", *SHARED, "--choice",
             *OWN, "--recommended", "1", "--request-id", str(uuid4()))
    waiting = desk.call("fleet", "inbox")["data"]["attention"]["recorded_escalations"]
    desk.id = next(row["question_id"] for row in waiting if row["question_id"] != desk.first)
    return desk


def test_the_command_line_lists_the_choices_and_takes_one_by_its_number(desk):
    from claudlobby.__main__ import main
    waiting = {row["question_id"]: row for row in desk.call("fleet", "inbox")["data"]["attention"]["recorded_escalations"]}
    assert (waiting[desk.id]["choices"], waiting[desk.first]["choices"]) == (SHOWN, None)
    assert main(["--root", str(desk.root), "fleet", "inbox"]) == 0
    listed = {line.split("\t")[2]: line for line in desk.capsys.readouterr().out.splitlines() if line.startswith("task escalation")}
    assert listed[f"event={desk.id}"].endswith("\tchoices=2") and "choices" not in listed[f"event={desk.first}"]
    shown = desk.bot("task", "question", "show", desk.id)
    assert (shown["choices"], shown["chosen"], shown["state"]) == (SHOWN, None, "waiting")
    assert main(["--root", str(desk.root), "task", "question", "show", desk.id]) == 0
    printed = desk.capsys.readouterr().out.splitlines()
    assert printed[1:5] == ["One mailbox or several?", "  1. One shared mailbox (recommended): Everybody reads the same inbox.",
                            "  2. A mailbox each", "It waits for an answer."]
    data = desk.call("task", "question", "answer", desk.id, "--choice", "2", "--text", "From Monday.", "--request-id",
                     str(uuid4()))["data"]
    assert (data["answer"], data["chosen"], data["state"]) == ("A mailbox each\nFrom Monday.", "A mailbox each", "answered")
    # The person saw the choices, and the words that go out, before the yes.
    assert "  2. A mailbox each\n" in desk.shown[-1] and "Your answer:\nA mailbox each\\nFrom Monday.\n" in desk.shown[-1]
    assert '{"answer": "A mailbox each\\nFrom Monday."}' in desk.sent[-1]


def test_a_choice_alone_is_an_answer_and_own_words_are_one_as_before(desk):
    data = desk.call("task", "question", "answer", desk.id, "--choice", "1", "--request-id", str(uuid4()))["data"]
    assert (data["answer"], data["chosen"]) == ("One shared mailbox", "One shared mailbox")
    desk.id = desk.first
    assert desk.answer("Yes, until noon.")["data"]["chosen"] is None


@pytest.mark.parametrize("words, why", [
    (("--choice", "3"), "the number of one of this question's 2 choices"),
    (("--choice", "0"), "the number of one of this question's 2 choices"),
    ((), "An answer needs --choice, --text or --file."),
])
def test_an_answer_that_names_no_choice_of_the_question_records_nothing(desk, words, why):
    refused = desk.call("task", "question", "answer", desk.id, *words, "--request-id", str(uuid4()), expected=2)["error"]
    assert why in refused["message"] and desk.events() == []
    desk.id = desk.first
    refused = desk.call("task", "question", "answer", desk.id, "--choice", "1", "--request-id", str(uuid4()), expected=2)["error"]
    assert "has no choices" in refused["message"] and desk.events() == []


@pytest.mark.parametrize("words, why", [
    (("--choice", "Yes"), "offers 2 to 4 choices, and this one has 1"),
    (("--choice", "Yes", "--choice", "No", "--recommended", "3"), "--recommended is the number of one of the 2 choices"),
    (("--recommended", "1"), "this question has none"),
    (("--choice", "Yes", "a line", "more", "--choice", "No"), "choice 1 takes its name"),
    (("--choice", "Yes", "--choice", "yes"), "two choices have the same name"),
])
def test_a_question_with_choices_that_cannot_be_is_refused_before_anything_is_recorded(desk, words, why):
    refused = desk.bot("task", "escalate", desk.task_id, "--question", "And the name?", *words, "--request-id",
                       str(uuid4()), expected=2)
    assert why in refused["message"]
    assert len(desk.call("fleet", "inbox")["data"]["attention"]["recorded_escalations"]) == 2
