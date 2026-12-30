"""What the command line says about a line that it can't read (#4156).

The command's name, the help it points at, the form of the answer and the reason come from the
commands that are registered, so none can be missing. The reason holds registered names only: a
value or an unknown word that was typed is not repeated. No test here runs a command: every line
ends in the parser.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re

import pytest

from claudlobby import command_result
from claudlobby.__main__ import _CliParser, _run

VALUE = "made-up-value-7"
KEY = "Zq7Xw9Vk3Jp5Tb8Nd2"  # a made-up key: no three characters in a row of it stand in a word of ours
STRAY = "there is an option before the command that does not belong there"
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


def _says(name: str, words, reason: str, *, in_json: bool, hint: str = "") -> tuple[str, str]:
    """Standard output and standard error, whole, so that a value has no place to stand in."""
    message, hint = f"invalid argument: {reason}", hint or f"inspect claudlobby {' '.join(words)} --help"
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
        in_json = bool(asked) or parser.get_default("json") is True
        assert _refused(cli, capsys, [*asked, *TWICE, *words]) == _says(
            name, words, "--fleet is there more than once", in_json=in_json), words
        if parser.get_default("extra") is None:  # `connector keys set` refuses unknown words with its own reason
            needs = [action for action in parser._actions if action.required]
            needs += [group for group in parser._mutually_exclusive_groups if group.required]
            if not needs:
                assert _refused(cli, capsys, [*words, f"--made-up={VALUE}", *asked]) == _says(
                    name, words, f"there is an option that `{' '.join(words)}` does not have", in_json=in_json), words
        checked += 1
    assert checked > 100


PANE = "hold-draft, discard-draft, ignore-input, hide-prompt, accept-input"
DECISIONS = "request, show, list, check, approve, decline, revoke"
STATES = "open, queued, assigned, active, blocked, completed, failed, cancelled, all"
ONE_TASK = "wi_" + "1" * 32


@pytest.mark.parametrize("line, words, reason", [
    # what is missing, all of it at once
    ("task show", 2, "TASK_ID is missing"),
    ("task permission revoke", 3, "permission_id, --request-id, --reason and --scope-sha256 are missing"),
    ("message reply", 2, "MESSAGE_ID, --request-id and one of --text or --file are missing"),
    ("host supervision reap-orphans", 3, "one of --dry-run or --apply is missing"),
    ("canary manager", 2, f"ID and one of {PANE} are missing"),
    # an option and its value
    ("task list --limit", 2, "--limit lacks its value"),
    (f"task list --limit --bot {KEY}", 2, "--limit lacks its value"),
    (f"task list --json={KEY}", 2, "--json takes no value"),
    (f"task list --state {KEY}", 2, f"--state takes one of: {STATES}"),
    (f"task list --state={KEY}", 2, f"--state takes one of: {STATES}"),
    (f"task list --limit {KEY}", 2, "--limit takes a whole number"),
    (f"task recheck --max-age-h {KEY}", 2, "--max-age-h takes a number"),
    # a word where only some words can stand
    ("task permission", 2, f"after `task permission` comes one of: {DECISIONS}"),
    (f"task permission {KEY}", 2, f"after `task permission` comes one of: {DECISIONS}"),
    (f"canary manager made-up-id {KEY}", 2, f"after ID comes one of: {PANE}"),
    # two options, one option twice, one without a value
    ("bot compact alpha --carry-on --cancel", 2, "--carry-on and --cancel can't be used together"),
    (f"message reply {KEY} --file {KEY} --request-id {KEY} --text {KEY}", 2,
     "--file and --text can't be used together"),
    (f"--host {KEY} --host={KEY} task list", 2, "--host is there more than once"),
    ("--fleet= task list", 2, "--fleet lacks its value"),
    # what no argument takes
    (f"task list {KEY}", 2, "there is a word too many"),
    (f"task show {ONE_TASK} -5", 2, "there is a word too many"),
    (f"task list --made-up {KEY}", 2, "there is an option that `task list` does not have"),
    (f"task list -{KEY}", 2, "there is an option that `task list` does not have"),
    (f"--made-up={KEY} task list", 2, "there is an option that `task list` does not have"),
    (f"task list --fleet {KEY}", 2, "--fleet belongs before `task`"),
    (f"task list --fleet={KEY}", 2, "--fleet belongs before `task`"),
    (f"--state={KEY} task list", 2, "--state belongs after `task list`"),
    (f"task --fleet {KEY} list", 1, "--fleet belongs before `task`"),
    (f"task --made-up {KEY} list", 1, "there is an option that `task` does not have"),
    ("task -5 list", 1, "there is an option that `task` does not have"),
    (f"task permission -5 {KEY}", 2, "there is an option that `task permission` does not have"),
    # a short form
    (f"task list --s {KEY}", 2, "an option is shortened so that more than one fits"),
    # where the parser's names can't tell, or would name what the help leaves out
    (f"task list --fle {KEY}", 2, "command syntax"),
    (f"bot compact {KEY} -- --cancel", 2, "command syntax"),
    ("host owner api", 3, "command syntax"),
    ("host owner setup --stdio --stdio-status", 3, "command syntax"),
])
def test_the_reason_names_what_is_registered(cli, capsys, line, words, reason):
    argv = line.split()
    at = argv.index(next(word for word in argv if word in ("task", "message", "host", "canary", "bot")))
    named = argv[at:at + words]
    says = [_says(".".join(named), named, reason, in_json=in_json) for in_json in (False, True)]
    assert _refused(cli, capsys, argv) == says[0]
    assert _refused(cli, capsys, ["--json", *argv]) == says[1]


def test_a_usage_error_of_message_list_is_text_without_json(cli, capsys):
    assert _refused(cli, capsys, ["message", "list", "--limit", VALUE]) == _says(
        "message.list", ("message", "list"), "--limit takes a whole number", in_json=False)


def _groups(parser, words=()):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            if words:
                yield words, parser, action
            for word, below in action.choices.items():
                yield from _groups(below, (*words, word))


def test_a_group_names_the_words_that_its_help_page_lists(cli, capsys):
    """`host owner` has a word that its help page leaves out, and a word can be a private one."""
    named = {}
    for words, parser, group in _groups(cli):
        if words[0].startswith("_"):
            continue
        out, err = _refused(cli, capsys, [*words, KEY])
        said, _, listed = err.partition("comes one of: ")
        named[" ".join(words)] = listed = listed.partition("\n")[0].split(", ")
        assert (out, said) == ("", f"invalid argument: after `{' '.join(words)}` "), words
        assert err.endswith(f"\ninspect claudlobby {' '.join(words)} --help\n"), words
        page = parser.format_help()
        assert set(listed) == {word for word in group.choices if not word.startswith("_")
                               and re.search(rf"(?<![\w-]){word}(?![\w-])", page)}, words
    assert "setup" in named["host owner"] and "api" not in named["host owner"]
    assert {"task", "task permission", "host supervision", "connector keys", "plane"} < set(named)


def _wrong_lines(cli):
    """Lines with the key in each place where a mistake can stand, for every public command."""
    for flag in ("--made-up", "--reason", "-x", f"--{KEY}", f"--fleet {KEY}", f"-v {KEY}"):
        for rest in ([], ["task", "list"]):
            yield [flag, KEY, *rest]
            yield [f"{flag}={KEY}", KEY, *rest]
            yield [f"{flag}={KEY} {KEY}", *rest]
            yield ["--fleet", KEY, flag, f"{KEY} {KEY}", *rest]
    for short in ("--json=", "--seed=", "--h=", "--h", "-h", "--fleet=x --fleet="):
        yield [*f"{short}{KEY}".split(), "--fleet"]
        yield [*f"{short}{KEY}".split(), "no-command"]
        yield ["--", *f"{short}{KEY}".split()[-1:]]
    for words, parser in _commands(cli):
        if parser.get_default("public_command") is None:
            continue
        if len(words) > 1:
            yield [*words[:-1], KEY]
            yield [*words[:-1], "--reason", KEY, words[-1]]
            yield [*words[:-1], f"--reason={KEY} {KEY}", words[-1]]
        for left in (KEY, f"--{KEY}", f"--{KEY}={KEY}", f"-{KEY}", f"--json{KEY}", f"--json={KEY}", f"--fleet={KEY}"):
            yield [*words, left]
            yield [*words, *[KEY] * 6, left]
        yield [f"--{KEY}", *words]
        yield [f"--{KEY}={KEY}", *words, KEY]
        yield [f"--fleet={KEY}", "--fleet", KEY, *words]
        for action in parser._actions:
            if isinstance(action, argparse._HelpAction):
                continue  # answers with the help page, whatever comes after it
            for option in action.option_strings:
                yield [*words, option, KEY, KEY]
                yield [*words, f"{option}={KEY}", KEY]
                yield [*words, f"{option}{KEY}"]
                yield [*words, option, f"--{KEY}"]


def test_a_key_typed_in_any_wrong_place_stands_nowhere_in_the_answer(cli, capsys):
    parts = {KEY[at:at + 3] for at in range(len(KEY) - 2)}
    refused = 0
    for count, argv in enumerate(_wrong_lines(cli)):
        line = ["--json", *argv] if count % 2 else argv
        try:
            cli.parse_args(line)
        except SystemExit as end:
            said = "".join(capsys.readouterr())
            refused += end.code == 2
            assert not [part for part in parts if part in said], line
    assert refused > 5000


def test_the_reason_does_not_come_from_argparses_words(cli, capsys, monkeypatch):
    """They can repeat what was typed, and they differ between Python versions."""
    monkeypatch.setattr(argparse, "_", lambda text: "other words, " + text)
    monkeypatch.setattr(argparse, "ngettext", lambda one, many, count: "other words, " + one)
    for argv, reason in ((["task", "show"], "TASK_ID is missing"),
                         (["task", "list", "--limit"], "--limit lacks its value"),
                         (["task", "list", KEY], "there is a word too many"),
                         (["bot", "compact", "alpha", "--cancel", "--carry-on"],
                          "--cancel and --carry-on can't be used together")):
        assert _refused(cli, capsys, argv) == _says(".".join(argv[:2]), argv[:2], reason, in_json=False)


A_BOT_FILE = ("Write the bot in a file, one line each, and name it with --config: `name: designer`, "
              "`expertise: [software-engineering]`, `mission: Draw each page before it is built.` "
              "The jobs: claudlobby library list")


@pytest.mark.parametrize("line, reason, hint", [
    ("bot add", "--config is missing", A_BOT_FILE),
    (f"bot add --start {KEY}", "--config is missing", A_BOT_FILE),
    (f"bot add {KEY}", "--config is missing", A_BOT_FILE),
    # each other wrong line, and the command beside it, point at the help page
    ("bot add --config", "--config lacks its value", ""),
    (f"bot add --config {KEY} {KEY}", "there is a word too many", ""),
    ("fleet add", "--config is missing", ""),
])
def test_bot_add_without_its_file_says_what_to_write(cli, capsys, line, reason, hint):
    words = line.split()[:2]
    for in_json in (False, True):
        assert _refused(cli, capsys, ["--json"] * in_json + line.split()) == _says(
            ".".join(words), words, reason, in_json=in_json, hint=hint)


@pytest.mark.parametrize("given, reason", [
    ([], "permission_id, --request-id, --reason and --scope-sha256 are missing"),
    ([KEY, "--request-id", KEY, "--reason", KEY], "--scope-sha256 is missing"),
])
def test_a_decision_away_from_a_terminal_names_what_is_missing(cli, capsys, given, reason):
    words = ["task", "permission", "approve"]
    args = cli.parse_args([*words, *given, "--json"])
    assert args.func(args) == 2
    assert tuple(capsys.readouterr()) == _says("task.permission.approve", words, reason, in_json=True)


@pytest.mark.parametrize("before", [
    ["--root", "task", "-v"], ["--root=task", "--seed"], ["--fleet", "message", "--verbose"], ["--host", "task"],
    ["--roo", "task"], [f"--made-up={VALUE}"],
], ids=" ".join)
def test_what_stands_before_the_command_is_not_taken_for_it(cli, capsys, before):
    assert _refused(cli, capsys, [*before, "bot", "show", f"--made-up={VALUE}"]) == _says(
        "bot.show", ("bot", "show"), "BOT is missing", in_json=False)


@pytest.mark.parametrize("asked", [[], ["--json"]], ids=["as text", "as JSON"])
def test_a_first_word_that_is_no_command_stays_with_argparse(cli, capsys, asked):
    """The one place where a typed word is repeated, so that whoever mistyped a command's name sees which one. It is
    repeated only where nothing before it could have taken it for a value."""
    out, err = _refused(cli, capsys, [*asked, "--fleet", KEY, VALUE, "--made-up=another-value"])
    assert out == "" and f"error: argument cmd: invalid choice: '{VALUE}'" in err
    assert KEY not in err and "another-value" not in err


@pytest.mark.parametrize("line, reason", [
    (["--made-up", VALUE, "task", "list"], STRAY), (["--reason", VALUE, "task", "list"], STRAY),
    (["--json", "--fleet", VALUE, "-x", VALUE], STRAY), ([f"--reason={VALUE} and more", "task", "list"], STRAY),
    ([f"--json={VALUE}", "no-command"], "--json takes no value"), (["--fleet"], "--fleet lacks its value"),
    ([f"--h={VALUE}"], "an option is shortened so that more than one fits"),
    (["--", f"--fleet={VALUE}"], STRAY), (["-5", "task", "list"], STRAY), ([f"-5{VALUE}", "no-command"], STRAY),
], ids=lambda given: " ".join(given) if isinstance(given, list) else "")
def test_a_line_that_names_no_command_is_refused_with_registered_names_too(cli, capsys, line, reason):
    out, err = _refused(cli, capsys, line)
    assert out == "" and err.startswith("usage: claudlobby ") and err.endswith(f"\nclaudlobby: error: {reason}\n")
    assert VALUE not in err


@pytest.mark.parametrize("asked", [[], ["--json"]], ids=["as text", "as JSON"])
def test_a_command_is_found_behind_a_text_that_begins_with_a_short_option(cli, capsys, asked):
    """Python 3.12 and later take the option and leave the rest of the text over, earlier ones refuse it there."""
    assert _refused(cli, capsys, [*asked, f"-v {KEY}", "task", "list"]) in [
        _says("task.list", ("task", "list"), reason, in_json=bool(asked))
        for reason in ("--verbose takes no value", "there is a word too many")]


@pytest.mark.parametrize("line", [["task", KEY], ["task", "list", KEY], ["task", "list", "--limit", KEY]],
                         ids=["a word", "a word left over", "a value"])
def test_argparses_sentence_is_not_used_where_the_command_is_not_found_again(cli, capsys, monkeypatch, line):
    """The line is read a second time to name its command. Where that finds none although argparse did, nobody knows
    what is wrong with it."""
    monkeypatch.setattr(command_result, "_named_by", lambda parser, tokens: ([], "", False, None))
    out, err = _refused(cli, capsys, line)
    assert out == "" and err.startswith("usage: claudlobby ") and err.endswith(": error: command syntax\n")
    assert KEY not in err


def test_an_option_with_a_reader_of_its_own_repeats_no_value_without_a_command(capsys):
    parser = command_result.ResultArgumentParser(prog="claudlobby")
    parser.add_argument("--day", type=datetime.date.fromisoformat)
    parser.add_subparsers(dest="cmd", required=True).add_parser("task")
    out, err = _refused(parser, capsys, ["--day", KEY])
    assert out == "" and err.endswith("\nclaudlobby: error: command syntax\n") and KEY not in err


def test_nothing_is_called_missing_where_argparse_takes_values_in_another_way(cli, capsys, monkeypatch):
    """The arguments that a line gave are noted in one of argparse's own steps, which a later Python can leave out."""
    monkeypatch.delattr(command_result.ResultArgumentParser, "_get_values")
    words = ("message", "reply")
    assert _refused(cli, capsys, [*words, VALUE, "--text", VALUE]) == _says(
        "message.reply", words, "command syntax", in_json=False)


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
