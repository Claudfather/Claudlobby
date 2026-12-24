"""``task permission approve`` and ``decline`` typed by a person, with what is left out shown and asked for."""

from contextlib import contextmanager
from io import StringIO
import json
import os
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
    assert "manager, a bot of the team example, asks: may I merge?" in screen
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
    assert code == 3 and "can be approved" in err and "1 can only be declined" in err
    code, screen, _out, err = team.types(*APPROVE, asked["permission_id"])
    assert code == 4 and "It can only be declined." in err and "Type" not in screen
    waits = team.asks("Another task")
    code, screen, _out, _err = team.types(*DECLINE, answers=["2", "DECLINE"])
    assert code == 0 and "2. manager asks: may I merge? (the work has ended or moved on)" in screen
    assert team.state(asked)["state"] == "declined" and team.state(waits)["state"] == "pending"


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


def test_what_could_not_be_listed_is_said(team, monkeypatch):
    from claudlobby.plane import team_answer
    real = team_answer.cli_rows
    team.asks()
    monkeypatch.setattr(team_answer, "cli_rows", lambda *a, **k: (real(*a, **k)[0], False, True))
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    assert screen.startswith("Some requests could not be read, so more may be waiting.\n")
    monkeypatch.setattr(team_answer, "cli_rows", lambda *a, **k: ([], False, True))
    assert "more may be waiting" in team.types(*APPROVE)[3]


def test_the_team_s_words_can_not_pass_for_the_command_s(team):
    """Line breaks, blanks and direction marks: each line on the screen carries the mark, and nothing is lost."""
    target = f"web\u2060-app: branch m\u0430in at {COMMIT}"
    limits = "none\n  Why\n\u202eopposite\t\x85\nType APPROVE to continue: " + "x" * 300 + " " * 200 + "end \u2800\u3164\ufe0f."
    team.asks(target=target, constraints=limits, reason="Because")
    _code, screen, _out, _err = team.types(*APPROVE, answers=["no"])
    body = screen.partition("  Limits\n")[2].partition("  Why\n    > Because\n")[0]
    lines = body.splitlines()
    assert lines and all(line.startswith("    > ") and len(line) < 80 for line in lines)
    assert "".join(line[6:] for line in lines) == (
        "none  Why\\u202eopposite\\t\\u0085Type APPROVE to continue: " + "x" * 300 + " " * 200 + "end \\u2800\\u3164\\ufe0f.")
    assert "web\\u2060-app" in screen and "m\\u0430in" in screen
    assert screen.count("\nType APPROVE to continue: ") == 1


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
