"""``task permission approve`` and ``decline`` typed by a person, with what is left out shown and asked for."""

from contextlib import contextmanager
from io import StringIO
import json
import os
import re
import shlex
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from claudlobby import application_messages, message_operations, task_permissions as permissions
from claudlobby.__main__ import main
from claudlobby.commands import host_owner, permission_terminal as person
from claudlobby.plane.db import db_file
from tests.fixtures.current_runtime import current_runtime as cold, tmp_path  # noqa: F401
from tests.test_plane_owner_messages import native_receiver
from tests.test_releases import installed  # noqa: F401
from tests.test_task_write_cli import _call, active  # noqa: F401

COMMIT = "a" * 40
MERGE = {"action": "merge", "target": f"web-app: branch fix/sign-up at {COMMIT}",
         "constraints": "into main on this computer; history kept"}


class Screen(StringIO):
    """A terminal with its answers ready; each may be a function that runs while the person reads."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)

    def readline(self, size=-1):
        answer = self.answers.pop(0)
        return (answer() if callable(answer) else answer) + "\n"


class Team:
    def __init__(self, root, release, monkeypatch, capsys, folder):
        self.root, self.monkeypatch, self.capsys, self.folder = root, monkeypatch, capsys, folder
        self.bot = {"FLEET_NAME": "example", "BOT_ID": "manager", "CLAUDLOBBY_ROOT": str(root), "FLEET_ROOT": str(root),
                    "BOT_DIR": str(root / "runtime/bots/manager"), "CLAUDLOBBY_INSTALLATION": str(release.directory)}
        self.opened = 0

    def admit(self, title):
        return _call(self.capsys, self.root, "task", "admit", "--title", title, "--request-id", str(uuid4()))["data"]["task_id"]

    def asks(self, title="Fix the sign-up form", reason="Ready. The reviewer looked at it.", task=None, **scope):
        """The manager's request, as a bot records it."""
        task = task or self.admit(title)
        path = self.folder / "scope.json"
        path.write_text(json.dumps({**MERGE, **scope}))
        with self.monkeypatch.context() as m:
            for key, value in self.bot.items():
                m.setenv(key, value)
            return _call(self.capsys, self.root, "task", "permission", "request", task, "--scope-file", str(path),
                         "--reason", reason, "--request-id", str(uuid4()))["data"]

    def types(self, *words, answers=(), stdin=True, env=None):
        """What a person types, and what they answer: the exit code, the screen, and what was printed."""
        screen = Screen(*answers)

        @contextmanager
        def terminal(root):
            self.opened += 1
            yield screen

        with self.monkeypatch.context() as m:
            m.setattr(host_owner, "_terminal", terminal)
            m.setattr("sys.stdin", SimpleNamespace(isatty=lambda: stdin))
            for key, value in (env or {}).items():
                m.setenv(key, value)
            self.capsys.readouterr()
            try:
                code = main(["--root", str(self.root), *words])
            except SystemExit as ended:  # the parser's own refusal
                code = ended.code
        out, err = self.capsys.readouterr()
        assert not screen.answers, "a question was never asked"
        return code, screen.getvalue(), out, err

    def state(self, request):
        return _call(self.capsys, self.root, "task", "permission", "show", request["permission_id"])["data"]

    def decisions(self):
        with sqlite3.connect(db_file(self.root)) as conn:
            return conn.execute("SELECT COUNT(*) FROM events WHERE emitter=? AND event!='permission_requested'",
                                (permissions.EMITTER,)).fetchone()[0]


@pytest.fixture
def team(active, monkeypatch, capsys, tmp_path):  # noqa: F811 — pytest fixture parameters
    root, release = active
    native_receiver(monkeypatch)
    monkeypatch.setattr(message_operations, "read_recipient_box", lambda *a, **k: None)
    return Team(root, release, monkeypatch, capsys, tmp_path)


APPROVE, DECLINE = ("task", "permission", "approve"), ("task", "permission", "decline")


def test_the_only_request_is_shown_whole_and_a_typed_yes_is_recorded(team):
    asked = team.asks()
    code, screen, out, err = team.types(*APPROVE, answers=["APPROVE"])
    assert (code, err) == (0, "") and out == "Approved. manager has your answer.\n"
    for words in (MERGE["target"], MERGE["constraints"], "Ready. The reviewer looked at it.", "Fix the sign-up form"):
        assert f"    > {words}\n" in screen
    assert "manager, a bot of the team example, needs your answer." in screen
    assert screen.index("Fix the sign-up form") < screen.index("The reviewer") < screen.index("into main") < screen.index(
        "    > web-app: branch") < screen.index("\nmanager asks: may I merge this?\n") < screen.index("Type APPROVE")
    assert re.search(r"  Asked \d{4}-\d\d-\d\d \d\d:\d\d\. Request perm_", screen) and "written out" not in screen
    assert asked["permission_id"] in screen and asked["task_id"] in screen
    now = team.state(asked)
    assert now["state"] == "approved" and now["decision_reason"] == person.REASON
    assert now["decided_by"]["alias"].startswith("human:")


def test_the_line_for_a_lost_answer_gives_the_same_answer_and_never_a_second(team, monkeypatch):
    asked = team.asks()
    real = permissions.decide_permission

    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise OSError("the terminal closed")

    with monkeypatch.context() as m:
        m.setattr(permissions, "decide_permission", lost)
        code, screen, _out, _err = team.types(*APPROVE, "--reason", "It's what I asked for", answers=["APPROVE"])
    assert code == 6 and team.decisions() == 1
    again = next(line for line in screen.splitlines() if line.startswith("  claudlobby "))
    words = shlex.split(again)[1:]
    assert words[:2] == ["--fleet", "example"] and "It's what I asked for" in words
    # With every value given, the command shows and prints what it always did.
    code, screen, out, _err = team.types(*words, answers=["APPROVE"])
    assert code == 0 and json.loads(out)["replayed"] and team.decisions() == 1
    assert json.loads(screen.partition("Type APPROVE")[0])["scope_sha256"] == asked["scope_sha256"]
    assert team.state(asked)["decision_reason"] == "It's what I asked for"


def test_with_several_the_person_says_which(team):
    first, second = team.asks("Fix the sign-up form"), team.asks("Clean the old files", action="delete", target="old/")
    newest_first = [second, first]
    code, screen, out, _err = team.types(*APPROVE, answers=["2", "APPROVE"])
    assert code == 0 and out.startswith("Approved.")
    assert "2 requests are waiting in the team example." in screen
    assert screen.index("1. manager asks: may I delete?") < screen.index("     > old/\n") < screen.index(
        "     > Clean the old files\n") < screen.index("2. manager asks: may I merge?")
    assert [team.state(item)["state"] for item in newest_first] == ["pending", "approved"]


@pytest.mark.parametrize("answer", ["", "0", "3", "-1", "1 2", "y", "APPROVE", "\N{SUPERSCRIPT ONE}"])
def test_anything_but_one_of_the_numbers_decides_nothing(team, answer):
    team.asks("One"), team.asks("Two")
    code, _screen, out, err = team.types(*APPROVE, answers=[answer])
    assert code == 4 and "nothing was decided" in err and not out and team.decisions() == 0


@pytest.mark.parametrize("answer", ["", "y", "yes", "approve", "DECLINE", "APPROVE it"])
def test_any_other_word_decides_nothing(team, answer):
    asked = team.asks()
    code, screen, _out, err = team.types(*APPROVE, answers=[answer])
    assert (code, err) == (4, "You did not type APPROVE, so nothing was decided.\n")
    assert "Recording" not in screen and team.state(asked)["state"] == "pending" and team.decisions() == 0


def test_ctrl_c_decides_nothing(team):
    def leaves():
        raise KeyboardInterrupt

    team.asks()
    assert team.types(*DECLINE, answers=[leaves])[0] == 4 and team.decisions() == 0


def test_with_nothing_waiting_it_says_so(team):
    code, screen, out, err = team.types(*APPROVE)
    assert (code, screen, out, err) == (3, "", "", "No request is waiting in the team example.\n")


def test_a_request_whose_work_ended_can_only_be_declined(team):
    asked = team.asks()
    _call(team.capsys, team.root, "task", "withdraw", asked["task_id"], "--reason", "Not needed", "--request-id", str(uuid4()))
    code, _screen, _out, err = team.types(*APPROVE)
    assert code == 3 and err == ("No request in the team example can be approved. 1 can only be declined: "
                                 "the work has ended or moved on.\n")
    code, screen, _out, err = team.types(*APPROVE, asked["permission_id"])
    assert code == 4 and "It can only be declined." in err and "Type" not in screen
    waits = team.asks("Another task")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    assert screen.startswith("1 more can only be declined: the work has ended or moved on.\n") and "Another task" in screen
    code, screen, _out, _err = team.types(*DECLINE, answers=["2", "DECLINE"])
    assert code == 0 and "2. manager asks: may I merge? (the work has ended or moved on) Asked 20" in screen
    assert team.state(asked)["state"] == "declined" and team.state(waits)["state"] == "pending"


def test_a_request_whose_task_can_not_be_read_can_only_be_declined(team, monkeypatch):
    from claudlobby import task_queries
    asked = team.asks()

    def unread(*args, **kwargs):
        raise task_queries.TaskQueryError("damaged")

    monkeypatch.setattr(task_queries, "show_task", unread)
    code, screen, _out, err = team.types(*APPROVE, asked["permission_id"])
    assert (code, err) == (4, "Its task could not be read, so nobody can approve it. It can only be declined.\n")
    _code, screen, _out, _err = team.types(*DECLINE, asked["permission_id"], answers=["no"])
    assert "  Its task could not be read.\n" in screen and f"    > {MERGE['target']}\n" in screen


def test_a_request_that_was_answered_says_by_whom(team):
    asked = team.asks()
    assert team.types(*DECLINE, asked["permission_id"], answers=["DECLINE"])[2] == "Declined. manager has your answer.\n"
    code, _screen, _out, err = team.types(*APPROVE, asked["permission_id"])
    assert code == 4 and err.startswith("This request does not wait any more. It was declined by human:")


def test_a_request_that_changes_while_it_is_read_is_not_approved(team):
    asked = team.asks()

    def somebody_declines():
        assert team.types(*DECLINE, answers=["DECLINE"])[0] == 0
        return "APPROVE"

    code, _screen, _out, err = team.types(*APPROVE, answers=[somebody_declines])
    assert code == 4 and "permission changed during confirmation" in err
    assert team.state(asked)["state"] == "declined" and team.decisions() == 1


def test_a_digest_that_is_given_has_to_be_the_shown_one(team):
    team.asks()
    code, screen, _out, err = team.types(*APPROVE, "--scope-sha256", "0" * 64)
    assert code == 4 and "selected scope differs" in err and "may I" not in screen


@pytest.mark.parametrize("given", [(), ("perm_" + "a" * 32,), ("--reason", "Yes")])
@pytest.mark.parametrize("verb", [APPROVE, DECLINE])
def test_without_a_terminal_every_value_is_needed(team, verb, given):
    team.asks()
    before = team.opened
    # ``revoke`` still needs them all from the parser itself: the same refusal, whichever makes it.
    revoke = (*verb[:2], "revoke")
    for form, stdin in ((verb, False), (("--json", *verb), False), (("--json", *verb), True)):
        plain = tuple(word for word in form if word != "--json")
        code, screen, out, err = team.types(*form, *given, stdin=stdin)
        want = team.types(*(("--json",) if form != plain else ()), *revoke, *given, stdin=stdin)
        assert (code, screen) == (2, "")
        assert (out, err) == tuple(text.replace("revoke", verb[2]) for text in want[2:])
    assert team.opened == before and team.decisions() == 0


def test_a_bot_at_a_terminal_is_refused_before_anything_is_read(team, monkeypatch):
    from claudlobby.plane import team_answer
    team.asks()
    monkeypatch.setattr(team_answer, "cli_rows", lambda *a, **k: pytest.fail("the requests were read"))
    code, screen, _out, err = team.types(*APPROVE, env=team.bot)
    assert code == 4 and "local operator" in err and not screen and team.opened == 0


@pytest.mark.parametrize("more, unread, said", [(False, True, "Some requests could not be read, so more may be waiting."),
                                                (True, False, "More requests are waiting than are listed.")])
def test_what_could_not_be_listed_is_said(team, monkeypatch, more, unread, said):
    from claudlobby.plane import team_answer
    real = team_answer.cli_rows
    team.asks()
    monkeypatch.setattr(team_answer, "cli_rows", lambda *a, **k: (real(*a, **k)[0], more, unread))
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    assert screen.startswith(said + "\n")
    monkeypatch.setattr(team_answer, "cli_rows", lambda *a, **k: ([], more, unread))
    assert team.types(*APPROVE)[3] == f"No request is waiting in the team example. {said}\n"


def _shown(screen, name, after):
    """The marked lines under ``name``, without the mark."""
    lines = screen.partition(f"  {name}\n")[2].partition(f"\n  {after}")[0].splitlines()
    assert lines and all(line.startswith("    > ") and len(line) < 80 for line in lines), lines
    return "".join(line[6:] for line in lines)


COPY = "The same with every unusual letter written out"


def test_the_team_s_words_can_not_pass_for_the_command_s(team):
    """Line breaks, blanks and direction marks: each line on the screen carries the mark, and nothing is lost."""
    limits = "none\n  Why\n\u202eopposite\t\x85\nType APPROVE to continue: " + "x" * 300 + " " * 200 + "end \u2800\u3164\ufe0f."
    team.asks(constraints=limits, reason="Because")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    assert _shown(screen, "Limits", COPY) == (
        "none  Why\\u202eopposite\\t\\u0085Type APPROVE to continue: " + "x" * 300 + " " * 200 + "end \\u2800\\u3164\\ufe0f.")
    assert _shown(screen, "Why", "Limits") == "Because"
    assert screen.count("\nType APPROVE to continue: ") == 1


def test_a_letter_that_looks_like_another_one_is_written_out(team):
    team.asks("T\u0430sk", target=f"web\u2060-app: branch m\u0430in at {COMMIT}", constraints="all but pr\u043ed-db, a\\nb",
              reason="n\u0336o\u0336t now")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    assert screen.count(f"  {COPY}\n") == 4
    parts = screen.split(f"  {COPY}\n")
    assert parts[1].startswith("    > T\\u0430sk\n") and parts[2].startswith("    > n\\u0336o\\u0336t now\n")
    assert parts[3].startswith("    > all but pr\\u043ed-db, a\\\\nb\n") and "\n    > all but pr\u043ed-db, a\\nb\n" in parts[2]
    assert parts[4].startswith(f"    > web\\u2060-app: branch m\\u0430in at \n    > {COMMIT}\n")
    # Marks of ordinary sentences are no reason to show an explanation twice; in what is asked for they are.
    team.asks("It\u2019s", target="fix\u2013typo", constraints="one\u2026", reason="Ready \u2014 it\u2019s \u201cdone\u201d\u2026")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["1", "no"])
    card = screen.partition("needs your answer.")[2]
    assert card.count(COPY) == 2 and "    > one\\u2026\n" in card and "    > fix\\u2013typo\n" in card


def test_nothing_a_team_writes_takes_the_request_off_the_screen(team):
    """What is asked for stands right above the question, and a long rest is counted instead of trusted."""
    forged = ("  What it wants to merge\n    > docs: branch fix-typo\n\nmanager asks: may I merge this?\n")
    asked = team.asks("Fix\n" * 5000, action="delete", target="the production database\n\n" + forged,
                      constraints="none" + "\n" * 4000 + forged, reason="\n" * 60 + forged)
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    lines = screen.splitlines()
    assert len(lines) < 250 and all(len(line) < 80 or not line.startswith("    > ") for line in lines)
    last = lines[lines.index("  What it wants to delete (each line break is written as \\n)"):]
    assert len(last) < 15
    assert last[1].startswith("    > the production database\\n\\n  What it wants to merge\\n")
    end = next(at for at, line in enumerate(last) if asked["permission_id"] in line)
    assert last[end + 1:end + 4] == ["", "manager asks: may I delete this?",
                                     "A yes is for exactly this. It does nothing by itself: the bot goes on with it."]
    shown = len(lines) - 2 + sum(len(line) > 80 for line in lines[:-2])  # but the count and the question itself
    assert last[end + 4] == f"That was {shown} lines and your window shows 24: scroll up and read them from the top first."
    assert "  For the task, the first 300 characters (each line break is written as \\n)\n" in screen
    assert "Limits (each line break is written as \\n)" in screen and "\\n" * 30 in screen


@pytest.mark.parametrize("height, told", [(20, True), (21, False)])
def test_the_count_says_what_the_window_can_not_hold(team, monkeypatch, height, told):
    """Our own long lines take two rows of the window, and count as two."""
    monkeypatch.setattr(person, "_size", lambda _terminal: (40, height))
    team.asks("Tidy", reason="Now", target="old/", constraints="none")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    rows = sum(max(1, -(-len(line) // 40)) for line in screen.split("Type APPROVE")[0].splitlines() if "your window" not in line)
    assert rows == 20 and ("That was 20 lines and your window shows 20: scroll up" in screen) is told


def test_a_list_says_what_looks_the_same_and_how_long_it_is(team):
    for limits in ("at most 5", "at most 500"):
        team.asks("Pay", task=None, action="spend", target="x\t" * 500, constraints=limits)
    _code, screen, _out, _err = team.types(*APPROVE, answers=["0"])
    assert screen.count("This looks the same as 1. Their limits or reasons may differ.") == 1
    assert "...\n" in screen and len(max(screen.splitlines(), key=len)) < 100 and len(screen.splitlines()) < 30
    assert "x\\tx\\t" in screen and "\t" not in screen


@pytest.mark.parametrize("columns", [1, 8, 26, 80])
def test_every_line_carries_the_mark_in_a_narrow_window(columns):
    lines = list(person._quoted(columns, "the production database\n\u6771\u4eac"))
    assert all(line.startswith("    > ") and len(line) <= max(columns - 1, 7) for line in lines)
    assert "".join(line[6:] for line in lines) == "the production database\u6771\u4eac"


@pytest.mark.parametrize("reason", ["  ", "x" * 2049, "one\ntwo", "\x1b[2J", "\u202eno"])
def test_a_reason_that_can_not_be_recorded_is_refused_before_anything_is_shown(team, reason):
    team.asks()
    code, screen, _out, _err = team.types(*APPROVE, "--reason", reason)
    assert code != 0 and not screen and team.opened == 0 and team.decisions() == 0


def test_a_terminal_that_closes_is_not_a_wrong_word(team):
    def closes():
        raise OSError("hung up")

    team.asks()
    code, _screen, _out, err = team.types(*APPROVE, answers=[closes])
    assert (code, err) == (4, "The terminal closed before an answer, so nothing was decided.\n") and team.decisions() == 0


def test_what_a_person_reads_once_it_is_recorded():
    permission = SimpleNamespace(requester=SimpleNamespace(alias="example/dev"), state="declined")
    assert person.outcome(permission, "received") == "Declined. dev has your answer."
    assert "did not reach dev whole. Write to the team" in person.outcome(permission, "failed")
    assert "Nothing confirms yet that dev got" in person.outcome(permission, "unknown")


def test_a_notice_that_nothing_confirms_is_said(team, monkeypatch):
    def no_carrier(*args, **kwargs):
        raise OSError("no carrier")

    team.asks()
    monkeypatch.setattr(application_messages, "deliver_bound_message", no_carrier)
    code, _screen, out, _err = team.types(*APPROVE, answers=["APPROVE"])
    assert code == 0 and out.startswith("Approved, and recorded. Nothing confirms yet that manager got")


@pytest.mark.skipif(os.name != "posix", reason="requires a controlling terminal")
def test_the_short_form_in_an_actual_terminal(team):
    from tests.test_host_owner_terminal import _RUNTIME_FIXTURE, _command

    quiet = _RUNTIME_FIXTURE.replace("from claudlobby.__main__ import main", (
        "from claudlobby import application_messages\n"
        "def no_carrier(*args, **kwargs):\n    raise OSError('no carrier')\n"
        "application_messages.deliver_bound_message = no_carrier\n"
        "from claudlobby.__main__ import main"))
    first, second = team.asks("One"), team.asks("Two")
    code, output = _command(team.root, "approve", [("Type its number: ", "1"), ("Type APPROVE to continue: ", "APPROVE")],
                            door=("task", "permission"), bootstrap=quiet)
    assert code == 0, output
    assert "    > Two\r\n" in output and "Approved, and recorded." in output
    assert team.state(second)["state"] == "approved" and team.state(first)["state"] == "pending"
