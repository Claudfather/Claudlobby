"""What the command line says about a line that it can't read (#4156).

The command's name, the help it points at and the form of the answer come from the commands
that are registered, so none can be missing. No test here runs a command: every line ends in
the parser.
"""
from __future__ import annotations

import argparse
import json

import pytest

from claudlobby import command_result
from claudlobby.__main__ import _CliParser, _run

VALUE = "made-up-value-7"
TWICE = [f"--fleet={VALUE}", "--fleet", VALUE]


class _Built(Exception):
    """Carries the parser out of the program before it reads a line."""


@pytest.fixture(scope="module")
def cli():
    """The command line's own parser, with every command."""
    def built(self, args=None, namespace=None):
        raise _Built(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_CliParser, "parse_args", built)
        with pytest.raises(_Built) as done:
            _run([])
    return done.value.args[0]


def _commands(parser, words=()):
    groups = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
    for group in groups:
        for word, below in group.choices.items():
            yield from _commands(below, (*words, word))
    if not groups:
        yield words, parser


def _refused(cli, capsys, argv) -> tuple[str, str]:
    with pytest.raises(SystemExit) as end:
        cli.parse_args(argv)
    assert end.value.code == 2, argv
    printed = capsys.readouterr()
    return printed.out, printed.err


def _says(name: str, words, *, in_json: bool) -> tuple[str, str]:
    """Standard output and standard error, whole, so that a value has no place to stand in."""
    message, hint = "invalid argument: command syntax", f"inspect claudlobby {' '.join(words)} --help"
    if not in_json:
        return "", f"{message}\n{hint}\n"
    return json.dumps({
        "schema_version": 1, "ok": False, "command": name, "request_id": None, "release_id": None, "data": {},
        "error": {"code": "invalid_argument", "message": message, "retryable": False, "hint": hint},
    }, sort_keys=True, separators=(",", ":")) + "\n", ""


@pytest.mark.parametrize("asked", [[], ["--json"]], ids=["as text", "as JSON"])
def test_every_public_command_is_named_and_no_value_is_repeated(cli, capsys, asked):
    checked = 0
    for words, parser in _commands(cli):
        name = parser.get_default("public_command")
        if name is None:
            continue
        says = _says(name, words, in_json=bool(asked) or parser.get_default("json") is True)
        assert _refused(cli, capsys, [*asked, *TWICE, *words]) == says, words
        if parser.get_default("extra") is None:  # `connector keys set` refuses unknown words with its own reason
            assert _refused(cli, capsys, [*words, f"--made-up={VALUE}", *asked]) == says, words
        checked += 1
    assert checked > 100


@pytest.mark.parametrize("line, name", [
    (f"message open --made-up {VALUE}", "message.open"),
    (f"task recheck --max-age-h {VALUE}", "task.recheck"),
    (f"task permission list {VALUE}", "task.permission.list"),
    (f"canary manager made-up-id {VALUE}", "canary.manager"),
    (f"plane serve {VALUE}", "plane.serve"),
])
def test_a_wrong_value_is_answered_with_the_commands_own_help(cli, capsys, line, name):
    argv = line.split()
    assert _refused(cli, capsys, argv) == _says(name, name.split("."), in_json=False)
    assert _refused(cli, capsys, ["--json", *argv]) == _says(name, name.split("."), in_json=True)


def test_a_command_that_answers_in_json_unasked_refuses_in_json_too(cli, capsys):
    assert _refused(cli, capsys, ["message", "list", "--limit", VALUE]) == _says(
        "message.list", ("message", "list"), in_json=True)


@pytest.mark.parametrize("group", ["task", "task permission", "host supervision", "connector keys", "plane"])
def test_a_wrong_word_after_a_group_names_that_group(cli, capsys, group):
    words = group.split()
    for rest in ([VALUE], []):
        assert _refused(cli, capsys, [*words, *rest]) == _says(".".join(words), words, in_json=False)
    assert _refused(cli, capsys, ["--json", *words, VALUE]) == _says(".".join(words), words, in_json=True)


@pytest.mark.parametrize("before", [
    ["--root", "task", "-v"], ["--root=task", "--seed"], ["--fleet", "message", "--verbose"], ["--host", "task"],
    ["--roo", "task"], [f"--made-up={VALUE}"],
], ids=" ".join)
def test_what_stands_before_the_command_is_not_taken_for_it(cli, capsys, before):
    assert _refused(cli, capsys, [*before, "bot", "show", f"--made-up={VALUE}"]) == _says(
        "bot.show", ("bot", "show"), in_json=False)


@pytest.mark.parametrize("asked", [[], ["--json"]], ids=["as text", "as JSON"])
def test_a_first_word_that_is_no_command_stays_with_argparse(cli, capsys, asked):
    """The one place where a typed word is repeated. It stands where the command's name belongs, so it is
    no value of an option or an argument, and whoever mistyped a name has to see which one."""
    out, err = _refused(cli, capsys, [*asked, VALUE, "--made-up=another-value"])
    assert out == "" and f"error: argument cmd: invalid choice: '{VALUE}'" in err and "another-value" not in err


def test_a_private_command_and_a_line_without_one_stay_with_argparse(cli, capsys):
    for argv, says in ((["_handoff-files", "watch"], "claudlobby _handoff-files: error: the following"),
                       (["--json"], "claudlobby: error: the following arguments are required: cmd")):
        out, err = _refused(cli, capsys, argv)
        assert out == "" and says in err


def test_the_commands_are_looked_through_only_when_there_is_an_error_to_word(cli, capsys, monkeypatch):
    def looked(*args):
        raise AssertionError("a line that can be read needs no name for an error")
    monkeypatch.setattr(command_result, "_named_by", looked)
    assert cli.parse_args(["task", "show", "wi_" + "1" * 32]).public_command == "task.show"
    with pytest.raises(AssertionError, match="needs no name"):
        cli.parse_args(["task", "show"])


def test_an_error_after_the_line_was_read_is_argparses_own(cli, capsys):
    assert cli.parse_args(["bot", "show", "alpha"]).public_command == "bot.show"
    with pytest.raises(SystemExit) as end:
        cli.error("a reason of the program's own")
    printed = capsys.readouterr()
    assert (end.value.code, printed.out) == (2, "")
    assert printed.err.endswith("claudlobby: error: a reason of the program's own\n")
