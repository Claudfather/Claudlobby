"""``task question answer`` and ``task feedback`` typed by a person with the ID and the words alone."""

from contextlib import closing
import json
import re
import shlex
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from claudlobby import operation_context
from claudlobby.__main__ import main
from claudlobby.commands.task_left_out import _quoted
from claudlobby.plane.db import connect_ro, db_file
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_plane_owner_feedback import receiver
from tests.test_releases import installed  # noqa: F401
from tests.test_task_questions import desk  # noqa: F401
from tests.test_task_write_cli import _call, _counts, active  # noqa: F401

REPEAT = "If no result shows, run this. It never sends twice:"

#: The shells that a person pastes the printed command into, with the history signs on, as at a prompt. A Mac's bash is
#: 3.2. zsh is read where there is one, with a setting that some people have.
SHELLS = [(["/bin/bash", "--norc"], "set -o history\nset -o histexpand\n")]
if shutil.which("zsh"):
    SHELLS.append(([shutil.which("zsh"), "-f", "-i"], "setopt magic_equal_subst\n"))

#: Words that a shell, or the command itself, could take for something else.
ODD = {"dash": "-word", "equals sign": "=word", "equals sign behind a colon": "a:=ls",
       "lines with a quote before !": "It's\nready now!"}


def _repeat(text):
    """The words of the command that ``text`` gives for a repeat, without the program's own name."""
    line = text.partition(REPEAT + "\n")[2] or text.partition("It never sends twice:\n")[2]
    words = shlex.split(line.strip().splitlines()[0])
    assert words[0] == "claudlobby", text
    return words[1:]


# --- the answer to a question ---------------------------------------------------------------------------------

def _answers(desk, *words, expected=0):  # noqa: F811
    desk.capsys.readouterr()
    code = main(["--root", str(desk.root), "--fleet", "example", "task", "question", "answer", desk.id, *words])
    out, err = desk.capsys.readouterr()
    assert code == expected, out + err
    return out, err


def test_an_answer_needs_the_id_and_the_words(desk):  # noqa: F811
    out, err = _answers(desk, "--text", "Yes, it's fine.")
    assert (out, err) == ("Your answer is saved. Nothing confirms yet that manager got it.\n", "")
    shown = desk.shown[0]
    assert "Your answer:\nYes, it's fine.\n" in shown and "Recording your answer. " + REPEAT in shown
    again = _repeat(shown)
    assert again[:-1] == ["--root", str(desk.root), "--fleet", "example", "task", "question", "answer", desk.id,
                          "--text=Yes, it's fine.", "--request-id"]
    assert str(UUID(again[-1])) == again[-1]
    # The line again is the same answer, neither recorded nor sent a second time.
    assert main(again) == 0 and len(desk.events()) == len(desk.sent) == 1
    assert "Nothing confirms yet" in desk.capsys.readouterr().out
    # The short form again is another answer, and one question has one.
    _out, err = _answers(desk, "--text", "Yes, it's fine.", expected=4)
    assert "answered already" in err and len(desk.sent) == 1


def test_an_answer_from_a_file_is_repeated_from_any_folder(desk, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "my answer.txt").write_text("Yes, from the file.")
    monkeypatch.chdir(tmp_path)
    _answers(desk, "--file", "my answer.txt")
    again = _repeat(desk.shown[0])
    assert again[again.index("--file") + 1] == str(tmp_path / "my answer.txt")
    monkeypatch.chdir("/")
    assert main(again) == 0 and len(desk.events()) == len(desk.sent) == 1


def _as_shells_read(line, folder):
    """The words of a printed command, as every one of ``SHELLS`` hands them on. Each has a session of its own: where the
    tests run in a terminal, zsh would read from that and wait."""
    read = []
    for shell, first in SHELLS:
        (folder / "words").write_bytes(b"")
        ran = subprocess.run(shell, cwd=folder, env={"PATH": "/usr/bin:/bin", "HOME": str(folder)},
                             capture_output=True, timeout=20, start_new_session=True,
                             input=f"{first}claudlobby() {{ printf '%s\\0' \"$@\" > words; }}\n{line}\n".encode())
        read.append((folder / "words").read_text().split("\0")[:-1])
        assert read[-1] == read[0] != [], (shell, ran.stderr)
    return read[0]


def test_an_answer_of_several_lines_is_repeated_on_one_and_reads_back_the_same(desk, tmp_path):  # noqa: F811
    text = "It's\nyes\\no\té 1"
    _answers(desk, "--text", text)
    line = desk.shown[0].partition(REPEAT + "\n")[2].strip()
    assert "\n" not in line and "\t" not in line and "é" in line
    assert "--text=" + text in _as_shells_read(line, tmp_path)


@pytest.mark.parametrize("text", ODD.values(), ids=ODD)
def test_an_answer_of_odd_words_is_repeated_as_it_was_given(desk, tmp_path, text):  # noqa: F811
    _answers(desk, "--text=" + text)
    again = _as_shells_read(desk.shown[0].partition(REPEAT + "\n")[2].strip(), tmp_path)
    assert main(again) == 0 and len(desk.events()) == len(desk.sent) == 1


def test_nothing_is_said_of_recording_before_the_word_is_typed(desk):  # noqa: F811
    desk.word = "no\n"
    _out, err = _answers(desk, "--text", "Yes", expected=4)
    assert err == "You did not type ANSWER, so nothing was recorded.\n" and REPEAT not in "".join(desk.shown)
    assert desk.events() == [] and desk.sent == []


def test_a_given_id_shows_and_says_what_it_always_did(desk):  # noqa: F811
    _answers(desk, "--text", "Yes", "--request-id", str(uuid4()))
    assert "Recording" not in desk.shown[0]


def test_where_only_the_command_can_send_the_answer_it_is_named_whole(desk):  # noqa: F811
    desk.outcome = "failed"
    (desk.root / "state/answers-to-send").write_text("in the way")
    out, _err = _answers(desk, "--text", "Yes")
    assert out.startswith("Your answer is saved, but manager did not get it. Start manager, then run this:\n  claudlobby ")
    desk.outcome = "submitted"
    assert main(shlex.split(out.partition("run this:\n")[2])[1:]) == 0
    assert len(desk.events()) == 1 and len(desk.sent) == 2


@pytest.mark.parametrize("problem", ["not proved", "gone"])
def test_an_answer_that_may_be_recorded_is_named_whole(desk, monkeypatch, problem):  # noqa: F811
    from claudlobby import task_questions
    from claudlobby.task_operations import TaskRecordingError
    real = task_questions.answer_question

    def lost(ctx, request_id, *args, **kwargs):
        real(ctx, request_id, *args, **kwargs)
        raise TaskRecordingError(request_id, "made up") if problem == "not proved" else sqlite3.OperationalError("made up")
    with monkeypatch.context() as patch:
        patch.setattr(task_questions, "answer_question", lost)
        _out, err = _answers(desk, "--text", "Yes", expected=6)
    assert "Run this once more. It never sends twice:\n  claudlobby " in err
    assert main(_repeat(err)) == 0 and len(desk.events()) == len(desk.sent) == 1


@pytest.mark.parametrize("words", [("--json",), ()], ids=["json", "no-terminal"])
def test_a_program_still_gives_the_answers_request_id(desk, monkeypatch, words):  # noqa: F811
    if not words:
        monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    out, err = _answers(desk, "--text", "Yes", *words, expected=2)
    assert "--request-id is missing" in (json.loads(out)["error"]["message"] if words else err)
    assert desk.shown == [] and desk.events() == []


def test_a_bot_and_a_timer_at_a_terminal_answer_nothing_with_the_short_form_either(desk, monkeypatch):  # noqa: F811
    for key in ("FLEET_NAME", "CLAUDLOBBY_FLEET", "CLAUDLOBBY_RELEASE_ID", "BOT_SERVICE", "CLAUDLOBBY_TIMER_CONTEXT"):
        with monkeypatch.context() as patch:
            patch.setenv(key, "example")
            out, err = _answers(desk, "--text", "Yes", expected=4)
        assert out == "" and REPEAT not in err
    assert desk.shown == [] and desk.events() == []


# --- a comment on a task ---------------------------------------------------------------------------------------

class Note:
    """The comment as a person types it at the computer, with a stand-in for the lead's session."""

    def __init__(self, active, monkeypatch, capsys, how):  # noqa: F811
        (self.root, self.release), self.patch, self.capsys = active, monkeypatch, capsys
        self.tty = True
        monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: self.tty))
        self.task = self.admit("human:reviewer")
        self.calls, _repairs = receiver(monkeypatch, **how)

    def as_person(self, alias, *argv):
        with self.patch.context() as patch:
            patch.setattr(operation_context, "_local_operator_alias", lambda: alias)
            return _call(self.capsys, self.root, *argv, "--request-id", str(uuid4()))["data"]

    def admit(self, alias):
        return self.as_person(alias, "task", "admit", "--title", "Write the page")["task_id"]

    def assign(self, bot="worker"):
        return self.as_person("human:reviewer", "task", "assign", self.task, "--bot", bot)["assignment_id"]

    def types(self, *words, expected=0):
        before = _counts(self.root)
        self.capsys.readouterr()
        with self.patch.context() as patch:
            patch.setattr(operation_context, "_local_operator_alias",
                          lambda: pytest.fail("a comment never takes the computer account's name"))
            code = main(["--root", str(self.root), *words])
        out, err = self.capsys.readouterr()
        assert code == expected, out + err
        self.recorded = _counts(self.root)[3] - before[3]
        return out, err

    def says(self, *words, text="Please use the darker blue.", expected=0):
        return self.types("--fleet", "example", "task", "feedback", self.task, "--text", text, *words, expected=expected)

    def row(self):
        with closing(connect_ro(db_file(self.root))) as conn:
            return tuple(conn.execute(
                "SELECT i.alias, c.assignment_id, c.body FROM communications c JOIN identity_registry i"
                " ON i.uid=c.sender_uid ORDER BY c.ingest_seq DESC LIMIT 1").fetchone())


@pytest.fixture
def note(active, monkeypatch, capsys, request):  # noqa: F811
    return Note(active, monkeypatch, capsys, getattr(request, "param", {}))


HAS_IT = "Your comment is saved, and manager has it. It reopens nothing: manager decides what comes next.\n"


def test_a_comment_needs_the_id_and_the_words(note):
    out, err = note.says()
    assert out == HAS_IT and note.recorded == 1
    assert err.startswith("Recording your comment as human:reviewer. Nobody has the task now. " + REPEAT + "\n  claudlobby ")
    again = _repeat(err)
    assert again[:-1] == ["--root", str(note.root), "--fleet", "example", "task", "feedback", note.task,
                          "--actor", "human:reviewer", "--expected-assignment", "none",
                          "--text=Please use the darker blue.", "--request-id"]
    assert note.row() == ("human:reviewer", None, "Please use the darker blue.")
    # The line again is the same comment, neither recorded nor sent a second time.
    out, err = note.types(*again)
    assert (out, err) == (HAS_IT, "") and note.recorded == 0 and len(note.calls) == 1


def test_a_comment_that_would_act_on_the_screen_is_written_out_and_reads_back_the_same(note, tmp_path):  # noqa: F811
    text = "It's\nyes\\no\t\x1b[2J \u202eé 1"
    _out, err = note.says(text=text)
    line = err.partition(REPEAT + "\n")[2].strip()
    assert "\x1b" not in err and "\u202e" not in err and "\n" not in line and "é" in line
    assert "--text=" + text in _as_shells_read(line, tmp_path)
    assert _quoted("/a/0\udce9.md") == "$'/a/0\\xe9.md'", "a file's name that is no UTF-8 is the same bytes again"


@pytest.mark.parametrize("text", ODD.values(), ids=ODD)
def test_a_comment_of_odd_words_is_repeated_as_it_was_given(note, tmp_path, text):  # noqa: F811
    _out, err = note.types("--fleet", "example", "task", "feedback", note.task, "--text=" + text)
    out, err = note.types(*_as_shells_read(err.partition(REPEAT + "\n")[2].strip(), tmp_path))
    assert (out, err) == (HAS_IT, "") and note.row()[2] == text and note.recorded == 0 and len(note.calls) == 1


def test_a_comment_says_whose_the_task_is_or_was(note):
    assignment = note.assign()
    _out, err = note.says()
    assert "human:reviewer. worker has the task now. If" in err and note.row()[1] == assignment
    assert _repeat(err)[_repeat(err).index("--expected-assignment") + 1] == assignment
    note.as_person("human:reviewer", "task", "withdraw", note.task, "--reason", "Finished with it")
    _out, err = note.says()
    assert "human:reviewer. The task has ended; worker had it last. If" in err and note.row()[1] is None
    note.task = note.admit("human:reviewer")
    note.as_person("human:reviewer", "task", "withdraw", note.task, "--reason", "Never begun")
    _out, err = note.says()
    assert "human:reviewer. The task has ended, and nobody had it. If" in err


def test_a_task_that_changes_hands_at_that_moment_gets_no_comment(note, monkeypatch):
    from claudlobby import application_tasks
    note.assign()
    real = application_tasks.feedback_bound_task

    def later(*args, **kwargs):
        note.as_person("human:reviewer", "task", "reassign", note.task, "--bot", "manager", "--reason", "Made up")
        return real(*args, **kwargs)
    monkeypatch.setattr(application_tasks, "feedback_bound_task", later)
    out, err = note.says(expected=4)
    assert out == "" and "task assignment changed since" in err and note.recorded == 0 and note.calls == []


def test_two_people_on_record_are_named_and_nobody_is_picked(note):
    note.admit("human:alex")
    before = _counts(note.root)
    out, err = note.says(expected=2)
    assert out == "" and err.startswith("2 people are on record here: human:alex, human:reviewer. Nothing was recorded.\n"
                                        "Run this with your name in place of NAME:\n  claudlobby ")
    assert _counts(note.root) == before and note.calls == []
    again = shlex.split(err.splitlines()[-1])[1:]
    assert again[4:-1] == ["task", "feedback", note.task, "--text=Please use the darker blue.", "--actor", "human:NAME",
                           "--request-id"] and str(UUID(again[-1])) == again[-1]
    out, err = note.types(*("human:alex" if word == "human:NAME" else word for word in again))
    assert "Recording your comment as human:alex. Nobody" in err and note.row()[0] == "human:alex" and out == HAS_IT
    note.assign()
    _out, err = note.says("--expected-assignment", "none", expected=2)
    assert " --expected-assignment none --actor human:NAME " in err, "what was given stays in the line"


def test_many_people_on_record_are_counted_and_some_of_them_named(note):
    for name in "abcdefg":
        note.admit("human:" + name)
    _out, err = note.says(expected=2)
    assert err.startswith("8 people are on record here: human:a, human:b, human:c, human:d, human:e and 3 more. "
                          "Nothing was recorded.\n")


def test_with_nobody_on_record_it_says_how_a_person_gets_there(note):
    with closing(sqlite3.connect(db_file(note.root))) as conn, conn:
        conn.execute("UPDATE identity_registry SET alias='person:reviewer' WHERE alias='human:reviewer'")
    out, err = note.says(expected=2)
    assert out == "" and err == ("Nobody is on record here as a person yet. Send the team a message once, with claudlobby "
                                 "message send: that puts you on record. Nothing was recorded.\n")
    assert note.calls == [] and note.recorded == 0


@pytest.mark.parametrize("note, words, code, looks", [
    ({"refused": True}, "Your comment is saved. It was not sent to manager, and it is not sent later: write to manager.", 5, False),
    ({"altered": True}, "Your comment is saved. It did not reach manager whole, and it is not sent again: write to manager.",
     5, False),
    ({"received": False}, "Your comment is saved. Nothing confirms yet that manager got it. Write to manager if the team does "
                          "not go on.", 5, True)], ids=["not-sent", "not-whole", "not-confirmed"], indirect=["note"])
def test_a_comment_that_did_not_arrive_says_so_and_never_goes_twice(note, words, code, looks):
    out, err = note.says(expected=code)
    assert out == "" and "\n" + words + "\n" in err
    assert ("Run this once more. It never sends twice:\n  claudlobby " in err) is looks
    _out, again = note.types(*_repeat(err), expected=code)
    assert words + "\n" in again and note.recorded == 0 and len(note.calls) == 1


def test_a_comment_that_may_not_be_recorded_says_so(note, monkeypatch):
    from claudlobby import task_operations
    from claudlobby.task_operations import TaskRecordingError

    def lost(ctx, request_id, *args, **kwargs):
        raise TaskRecordingError(request_id, "made up")
    with monkeypatch.context() as patch:
        patch.setattr(task_operations, "feedback", lost)
        _out, err = note.says(expected=6)
    assert ("\nNothing proves that your comment was saved, and nothing was sent to manager. If you read this twice, write the "
            "comment anew.\nRun this once more.") in err
    out, _err = note.types(*_repeat(err))
    assert out == HAS_IT and note.recorded == 1 and len(note.calls) == 1


@pytest.mark.parametrize("given, said", [
    ((), "--request-id, --actor and --expected-assignment are missing"),
    (("--actor", "human:reviewer", "--expected-assignment", "none"), "--request-id is missing"),
    (("--request-id", "11111111-1111-4111-8111-111111111111", "--actor", "human:reviewer"),
     "--expected-assignment is missing")])
def test_a_program_still_gives_every_value_of_a_comment(note, given, said):
    out, err = note.says("--json", *given, expected=2)
    answer = json.loads(out)
    assert answer["command"] == "task.feedback" and answer["error"]["code"] == "invalid_argument" and err == ""
    assert said in answer["error"]["message"] and answer["error"]["hint"] == "inspect claudlobby task feedback --help"
    note.tty = False
    out, err = note.says(*given, expected=2)
    assert said in err and note.recorded == 0 and note.calls == []


def test_a_program_that_gives_every_value_gets_the_fields_it_always_got(note):
    given = ("--actor", "human:reviewer", "--expected-assignment", "none", "--request-id", str(uuid4()))
    note.tty = False
    out, err = note.says("--json", *given)
    data = json.loads(out)["data"]
    assert err == "" and {"request_id", "fleet", "task_id", "assignment_id", "current_task_state", "recording", "outcome",
                          "replayed", "message_id", "notification", "receipt_observation"} <= data.keys()
    out, err = note.says(*given)
    assert (out, err) == (HAS_IT, "") and len(note.calls) == 1


@pytest.mark.parametrize("key", ["BOT_ID", "BOT_DIR", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT", "BOT_SERVICE",
                                 "CLAUDLOBBY_RELEASE_ID", "CLAUDLOBBY_NATIVE_ADMITTED"])
def test_a_bot_and_a_timer_at_a_terminal_comment_nothing_with_the_short_form_either(note, monkeypatch, key):
    monkeypatch.setenv("CLAUDLOBBY_ROOT", str(note.root))
    monkeypatch.setenv("FLEET_NAME", "example")
    monkeypatch.setenv(key, "worker" if key == "BOT_ID" else str(note.root))
    out, err = note.says(expected=4)
    assert out == "" and "Recording" not in err and "on record" not in err
    assert note.recorded == 0 and note.calls == []


@pytest.mark.parametrize("words, said", [
    (("question", "answer", "made-up", "--text", "Yes"), "--request-id is missing"),
    (("feedback", "made-up", "--text", "Yes"), "--request-id, --actor and --expected-assignment are missing"),
    (("permission", "approve", "made-up"), "--request-id, --reason and --scope-sha256 are missing"),
    (("permission", "decline", "made-up"), "--request-id, --reason and --scope-sha256 are missing")])
def test_with_standard_input_closed_the_answer_is_the_one_without_a_terminal(words, said, monkeypatch, capsys):
    seen = []
    for stdin in (SimpleNamespace(isatty=lambda: False), None):  # None is what Python has when it is closed
        monkeypatch.setattr("sys.stdin", stdin)
        seen.append((main(["--root", "made-up", "task", *words]), *capsys.readouterr()))
    assert seen[0] == seen[1] and seen[0][:2] == (2, "") and said in seen[0][2]


@pytest.mark.parametrize("words", [("task", "question", "answer"), ("task", "feedback")])
def test_the_help_says_what_may_be_left_out(words, capsys):
    with pytest.raises(SystemExit) as ended:
        main([*words, "--help"])
    out = re.sub(r"\s+", " ", capsys.readouterr().out)
    assert ended.value.code == 0 and "At a terminal the ID and" in out and "[--request-id UUID]" in out
    assert "Anywhere else, and with --json," in out
