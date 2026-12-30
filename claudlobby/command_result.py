"""Stdlib result contract for new public commands; legacy routes are unchanged."""

from __future__ import annotations

import argparse
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
import json
import shlex
import sys
from typing import Callable
from uuid import uuid4

from .reference_hints import PrefixHint, ReferenceHint


_EXITS = {"internal_error": 1, "selection_defect": 1, "invalid_argument": 2, "not_found": 3,
          "conflict": 4, "wrong_reference": 4, "ambiguous_reference": 4,
          "delivery_unknown": 5, "delivery_failed": 5, "notification_failed": 5,
          "notification_unverified": 5,
          "unavailable": 6, "spooled": 6, "commit_unknown": 5,
          "total_failure": 3, "downgrade": 4, "migration_required": 7,
          "release_mismatch": 7, "timeout": 8,
          "receipt_unobservable": 9, "receipt_mismatch": 10, "recording_degraded": 11}
_invocation = ContextVar("public_cli_invocation", default=None)  # the `_Reading` of the line that is being read


@dataclass(frozen=True)
class CommandError:
    code: str
    message: str
    retryable: bool = False
    hint: str | ReferenceHint | PrefixHint | None = None


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    command: str
    request_id: str | None
    release_id: str | None
    data: dict
    error: CommandError | None
    schema_version: int = 1

    @property
    def exit_code(self) -> int:
        return _EXITS[self.error.code] if self.error else 0


@dataclass(frozen=True)
class CommandOutput:
    data: dict
    release_id: str | None = None
    lines: tuple[str, ...] = ()
    after_flush: Callable[[], None] | None = None


class CommandFailure(Exception):
    def __init__(self, code: str, message: str, *,
                 hint: str | ReferenceHint | PrefixHint | None = None,
                 retryable: bool = False, data: dict | None = None,
                 release_id: str | None = None, partial_lines: tuple[str, ...] = (),
                 after_flush: Callable[[], None] | None = None):
        if code not in _EXITS:
            raise ValueError("unknown public error code")
        self.error = CommandError(code, message, retryable, hint)
        self.partial_lines = partial_lines
        self.after_flush = after_flush
        self.data = data if data is not None else {}
        self.release_id = release_id
        super().__init__(message)


def empty_fleet_conflict(path, size: int) -> CommandFailure:
    """Name an empty fleet.yaml by path and size, which hold no authored value (#2267)."""
    message = (f"fleet configuration is empty: {path} (0 bytes)" if size == 0 else
               f"fleet configuration holds no YAML document: {path} "
               f"({size} bytes of whitespace or comments)")
    return CommandFailure("conflict", message,
                          hint=f"restore {path} from its last good copy; where the file is tracked, "
                               f"`git -C {shlex.quote(str(path.parent))} log -- {shlex.quote(path.name)}` "
                               "lists the copies")


def selection_read_conflict(message: str, *, release_id: str | None = None,
                            hint: str = "retry the same read") -> CommandFailure:
    """A selection switched while a snapshot was read; no mutation is retried."""
    return CommandFailure("conflict", message, retryable=True, hint=hint,
                          release_id=release_id)


def emit(result: CommandResult, *, json_output: bool, lines: tuple[str, ...] = ()) -> int:
    if json_output:
        print(json.dumps(asdict(result), sort_keys=True, separators=(",", ":")))
    elif result.error:
        if lines:
            print("\n".join(lines))
        print(result.error.message, file=sys.stderr)
        if result.error.hint:
            hint = result.error.hint
            if isinstance(hint, ReferenceHint):
                if hint.next_command:
                    print(f"inspect claudlobby {shlex.join(hint.next_command)}", file=sys.stderr)
                elif hint.candidates:
                    for candidate in hint.candidates:
                        print(f"candidate {candidate.task_id}"
                              f"{f' / {candidate.assignment_id}' if candidate.assignment_id else ''}: "
                              f"claudlobby {shlex.join(candidate.command)}", file=sys.stderr)
                    if hint.total_matches > len(hint.candidates):
                        print(f"{hint.total_matches - len(hint.candidates)} more candidates; "
                              "select a canonical ID", file=sys.stderr)
            elif isinstance(hint, PrefixHint):
                for candidate in hint.candidates:
                    print(f"candidate {candidate.id}: claudlobby {shlex.join(candidate.command)}",
                          file=sys.stderr)
                if hint.total_matches > len(hint.candidates):
                    print(f"{hint.total_matches - len(hint.candidates)} more candidates; "
                          "give more of the ID", file=sys.stderr)
                if hint.next_command:
                    print(f"inspect claudlobby {shlex.join(hint.next_command)}", file=sys.stderr)
            else:
                print(hint, file=sys.stderr)
    else:
        print("\n".join(lines) if lines else f"{result.command}: complete")
    return result.exit_code


def execute(command: str, operation: Callable[[], CommandOutput], *, json_output: bool,
            request_id: str | None | Callable[[], str | None] = None) -> int:
    """Preserve handled partial results; unexpected exception text stays private."""
    lines = ()
    after_flush = None
    try:
        output = operation()
        after_flush = getattr(output, 'after_flush', None)
        lines = output.lines
        result = CommandResult(True, command, request_id, output.release_id, output.data, None)
    except CommandFailure as exc:
        lines = exc.partial_lines
        after_flush = exc.after_flush
        result = CommandResult(False, command, request_id, exc.release_id, exc.data, exc.error)
    except (ImportError, OSError) as exc:
        component = "application dependencies" if isinstance(exc, ImportError) else "host data access"
        result = CommandResult(False, command, request_id, None, {},
                               CommandError("unavailable", f"unavailable: {component}"))
    except Exception as exc:
        diagnostic = str(uuid4())
        # Exception messages/arguments can contain config values. The diagnostic
        # identifies this failure without printing those values or a traceback.
        print(f"diagnostic {diagnostic}: {type(exc).__name__}", file=sys.stderr)
        result = CommandResult(False, command, request_id, None, {},
                               CommandError("internal_error", f"internal error; see {diagnostic}"))
    if callable(request_id):
        # Interactive confirmation can allocate an ID during the operation.
        result = replace(result, request_id=request_id())
    status = emit(result, json_output=json_output, lines=lines)
    if after_flush is not None:
        sys.stdout.flush()
        if status != 0 and not json_output:
            sys.stderr.flush()
        try:
            after_flush()
        except (OSError, CommandFailure):
            print("Could not retire the local reference. Inspect claudlobby request pending.", file=sys.stderr)
    return status


def _named_by(parser: argparse.ArgumentParser, tokens: list[str]) -> tuple[list[str], str, bool, str | None]:
    """The registered command that ``tokens`` begin with: its words, its name, whether it answers in JSON, and the
    first option after its last word that does not belong there.

    Read from the parsers themselves, and only once there is an error to word. No words: the line
    names no command, or a private one."""
    words, stray, ended, rest = [], None, False, iter(tokens)
    for token in rest:
        if token == "--":
            ended = not words  # before the command, argparse takes what follows it for a word
            continue
        if token.startswith("-"):
            options = parser._option_string_actions
            typed, given, _ = token.partition("=")
            option = options.get(typed) or next(
                (options[name] for name in options if typed.startswith("--") and name.startswith(typed)), None)
            if option is None:
                word = token == "-" or parser._negative_number_matcher.match(token)
                stray = stray or (None if token == "-" else typed)
                if word or " " in token and (token.startswith("--") or token[:2] not in options):
                    break  # argparse takes it for a word
            else:
                stray = stray or (typed if ended else None)
                if option.nargs != 0 and not given:
                    next(rest, None)
            continue
        group = next((action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None)
        if group is None or token not in group.choices or token.startswith("_"):
            break
        words.append(token)
        parser, stray, ended = group.choices[token], None, False
    return (words, parser.get_default("public_command") or ".".join(words),
            "--json" in tokens or parser.get_default("json") is True, stray)


_SYNTAX = "command syntax"  # the reason where the registered names can't tell one


class _Reason(str):
    """Why a line is refused. Only registered names stand in it: a value or an unknown word that was typed does not."""


class _Reading:
    """A line while it is being read, and what the parsers noted on the way."""

    def __init__(self, parser: argparse.ArgumentParser, tokens: list[str]):
        self.parser, self.tokens = parser, tokens
        self.taken: dict[argparse.Action, bool] = {}  # each argument read so far, and whether the line gave it
        self.last: argparse.Action | None = None
        self.noted: tuple | None = None  # the parser, its argument and what is wrong if reading stops here
        self.unclear: argparse.ArgumentParser | None = None  # it met a short form that fits several options
        self.left: list[str] = []  # what no argument took
        self.command = ""  # the first word, once argparse has read it as a registered command


def missing(names: list[str]) -> str:
    return f"{_listed(names, 'and')} {'is' if len(names) == 1 else 'are'} missing"


def _listed(names: list[str], last: str) -> str:
    return f"{', '.join(names[:-1])} {last} {names[-1]}" if len(names) > 1 else names[0]


def _name(action: argparse.Action) -> str:
    """An argument as its help page names it."""
    if action.option_strings:
        return next((name for name in action.option_strings if name.startswith("--")), action.option_strings[0])
    return action.metavar if isinstance(action.metavar, str) else action.dest


def _about(action: argparse.Action, said: str) -> _Reason:
    """No reason names an argument that its help page leaves out."""
    return _Reason(_SYNTAX if action.help == argparse.SUPPRESS else f"{_name(action)} {said}")


def _words_of(action: argparse.Action) -> str:
    """The words that can stand for ``action``, as its help page lists them."""
    words = [str(word) for word in action.choices]
    if isinstance(action, argparse._SubParsersAction) and action.metavar is not None:
        words = [entry.dest for entry in action._choices_actions]  # a word without help is not on the page
    return ", ".join(word for word in words if not word.startswith("_"))


def _one_of(parser: argparse.ArgumentParser, action: argparse.Action, words: list[str]) -> _Reason:
    """The words an option takes, or those that can come next."""
    if action.option_strings:
        return _about(action, f"takes one of: {_words_of(action)}")
    placed = [each for each in parser._actions if not each.option_strings]
    at = placed.index(action)
    before = _name(placed[at - 1]) if at else f"`{' '.join(words)}`"
    return _Reason(f"after {before} comes one of: {_words_of(action)}")


def _left_over(reading: _Reading, words: list[str]) -> _Reason:
    """Nothing took it: an option that stands in the wrong place, one that is not registered, or a word."""
    options = [name for name in (token.partition("=")[0] for token in reading.left)
               if name.startswith("-") and name != "-" and " " not in name
               and not reading.parser._negative_number_matcher.match(name)]
    return _misplaced(reading, words, options) if options else _Reason("there is a word too many")


def _misplaced(reading: _Reading, words: list[str], options: list[str]) -> _Reason:
    """Where the first registered one of ``options`` belongs, or that the command has none of them."""
    if not words:
        return _Reason("there is an option before the command that does not belong there")
    parsers = [reading.parser]
    for word in words:
        group = next(action for action in parsers[-1]._actions if isinstance(action, argparse._SubParsersAction))
        parsers.append(group.choices[word])
    for name in options:
        if "--" in reading.tokens and name in parsers[-1]._option_string_actions:
            return _Reason(_SYNTAX)  # it can stand in its own place, behind a `--` that made a word of it
        for depth, parser in enumerate(parsers):
            if name in parser._option_string_actions:
                place = f"before `{words[depth]}`" if depth < len(words) else f"after `{' '.join(words)}`"
                return _about(parser._option_string_actions[name], f"belongs {place}")
            if name.startswith("--") and any(known.startswith(name) for known in parser._option_string_actions):
                return _Reason(_SYNTAX)  # a short form in the wrong place: its whole name would complete what was typed
    return _Reason(f"there is an option that `{' '.join(words)}` does not have")


class SingleSelector(argparse.Action):
    """An explicit destination must be unambiguous, even with equals syntax."""

    def __call__(self, parser, namespace, values, option_string=None):
        if not values.strip():
            parser.error(_about(self, "lacks its value"))
        if getattr(namespace, self.dest, None) is not None:
            parser.error(_about(self, "is there more than once"))
        setattr(namespace, self.dest, values)


class ResultArgumentParser(argparse.ArgumentParser):
    """Structured syntax errors for migrated routes, argparse behavior elsewhere.

    argparse's own sentence can repeat what was typed, and its words differ between Python versions, so it is never
    read. Each step that can refuse a line notes beforehand what would be wrong, and `error` puts that into words."""

    #: What to do next, by reason, where a command knows more than its help page. Fixed words: nothing typed goes in.
    hints: dict[str, str] = {}

    def parse_args(self, args=None, namespace=None):
        tokens = list(sys.argv[1:] if args is None else args)
        reset = _invocation.set(_Reading(self, tokens))
        try:
            return super().parse_args(tokens, namespace)
        finally:
            _invocation.reset(reset)

    def parse_known_args(self, args=None, namespace=None):
        """A command with an ``extra`` gets what is left over in that, and refuses it with a reason of its own."""
        given, rest = super().parse_known_args(args, namespace)
        if rest and isinstance(getattr(given, "extra", None), list):
            given.extra, rest = [*given.extra, *rest], []
        reading = _invocation.get()
        if reading and reading.parser is self:
            reading.left = rest
        return given, rest

    def _get_option_tuples(self, option_string):
        found = super()._get_option_tuples(option_string)
        reading = _invocation.get()
        if reading and len(found) > 1:
            reading.unclear = self
        return found

    def _note(self, action=None, said=None):
        reading = _invocation.get()
        if reading:
            reading.noted = action and (self, action, said)

    def _match_argument(self, action, arg_strings_pattern):
        self._note(action, "takes no value" if action.nargs == 0 else "lacks its value")
        return super()._match_argument(action, arg_strings_pattern)

    def _get_values(self, action, arg_strings):
        self._note()
        reading = _invocation.get()
        if reading:
            reading.last, reading.taken[action] = action, bool(arg_strings or action.option_strings)
        return super()._get_values(action, arg_strings)

    def _get_value(self, action, arg_string):
        if action.type in (int, float):
            self._note(action, "takes a whole number" if action.type is int else "takes a number")
        value = super()._get_value(action, arg_string)
        self._note()
        return value

    def _check_value(self, action, value):
        self._note(action)
        super()._check_value(action, value)
        self._note()
        reading = _invocation.get()
        if reading and reading.parser is self and isinstance(action, argparse._SubParsersAction):
            reading.command = value

    def _reason(self, reading, words, stray):
        if reading.left:
            return _left_over(reading, words)
        if reading.noted and reading.noted[0] is self:
            _, action, said = reading.noted
            if stray and isinstance(action, argparse._SubParsersAction):
                return _misplaced(reading, words, [stray])
            return _about(action, said) if said else _one_of(self, action, words)
        if getattr(sys.exc_info()[1], "argument_name", None):  # about one argument, and its value was read
            for group in self._mutually_exclusive_groups:
                pair = [action for action in group._group_actions
                        if action is reading.last or reading.taken.get(action)]
                if reading.last in pair and len(pair) > 1 and argparse.SUPPRESS not in [action.help for action in pair]:
                    pair.sort(key=list(reading.taken).index)
                    return _Reason(f"{_name(pair[0])} and {_name(pair[-1])} can't be used together")
            return _Reason(_SYNTAX)
        if reading.unclear is self:
            return _Reason("an option is shortened so that more than one fits")
        if not reading.taken:
            return _Reason(_SYNTAX)  # nothing is noted, not even the command: this argparse goes another way
        absent = [action for action in self._actions if action.required and action not in reading.taken]
        if len(absent) == 1 and absent[0].choices is not None and not absent[0].option_strings:
            return _one_of(self, absent[0], words)
        names = [_name(action) if action.option_strings or action.choices is None else f"one of {_words_of(action)}"
                 for action in absent if action.help != argparse.SUPPRESS]
        for group in self._mutually_exclusive_groups:
            if group.required and not any(reading.taken.get(action) for action in group._group_actions):
                names.append("one of " + _listed([_name(action) for action in group._group_actions
                                                  if action.help != argparse.SUPPRESS], "or"))
        return _Reason(missing(names) if names else _SYNTAX)

    def _without_command(self, reading, stray, message):
        """argparse's ``message`` stays for a private command, for a line without a command, and for a first word that
        is none, with nothing wrong before it: the one word that it repeats."""
        if reading.command or reading.left or self is not reading.parser:
            return message if reading.command.startswith("_") else _SYNTAX
        if (isinstance(reading.noted[1], argparse._SubParsersAction) and not stray if reading.noted else
                not reading.unclear and not getattr(sys.exc_info()[1], "argument_name", None)):
            return message
        return self._reason(reading, [], stray)

    def error(self, message):
        reading = _invocation.get()
        words, command, json_output, stray = (
            _named_by(reading.parser, reading.tokens) if reading else ([], "", False, None))
        if not words:  # no command to point at: argparse's form
            own = reading is None or isinstance(message, _Reason)
            return super().error(message if own else self._without_command(reading, stray, message))
        reason = message if isinstance(message, _Reason) else self._reason(reading, words, stray)
        result = CommandResult(False, command, None, None, {}, CommandError(
            "invalid_argument", f"invalid argument: {reason}",
            hint=self.hints.get(reason, f"inspect claudlobby {' '.join(words)} --help")))
        emit(result, json_output=json_output)
        self.exit(2)
