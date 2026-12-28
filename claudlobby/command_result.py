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
_invocation = ContextVar("public_cli_invocation", default=None)  # the parser and the line that it is reading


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


def _named_by(parser: argparse.ArgumentParser, tokens: list[str]) -> tuple[list[str], str, bool]:
    """The registered command that ``tokens`` begin with: its words, its name, and whether it answers in JSON.

    Read from the parsers themselves, and only once there is an error to word. No words: the line
    names no command, or a private one."""
    words, rest = [], iter(tokens)
    for token in rest:
        if token.startswith("-"):
            options = parser._option_string_actions
            option = options.get(token) or next(
                (options[name] for name in options if token.startswith("--") and name.startswith(token)), None)
            if option is not None and option.nargs != 0:
                next(rest, None)
            continue
        group = next((action for action in parser._actions if isinstance(action, argparse._SubParsersAction)), None)
        if group is None or token not in group.choices or token.startswith("_"):
            break
        words.append(token)
        parser = group.choices[token]
    return (words, parser.get_default("public_command") or ".".join(words),
            "--json" in tokens or parser.get_default("json") is True)


class SingleSelector(argparse.Action):
    """An explicit destination must be unambiguous, even with equals syntax."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None or not values.strip():
            parser.error("specify each destination selector once")
        setattr(namespace, self.dest, values)


class ResultArgumentParser(argparse.ArgumentParser):
    """Structured syntax errors for migrated routes, argparse behavior elsewhere."""
    def parse_args(self, args=None, namespace=None):
        tokens = list(sys.argv[1:] if args is None else args)
        reset = _invocation.set((self, tokens))
        try:
            return super().parse_args(tokens, namespace)
        finally:
            _invocation.reset(reset)

    def parse_known_args(self, args=None, namespace=None):
        """A command with an ``extra`` gets what is left over in that, and refuses it with a reason of its own."""
        given, rest = super().parse_known_args(args, namespace)
        if rest and isinstance(getattr(given, "extra", None), list):
            given.extra, rest = [*given.extra, *rest], []
        return given, rest

    def error(self, message):
        reading = _invocation.get()
        words, command, json_output = _named_by(*reading) if reading else ([], "", False)
        if not words:
            return super().error(message)
        # argparse's message can quote arbitrary argument values. Fixed wording
        # and an exact help route preserve the syntax contract without leaking.
        result = CommandResult(False, command, None, None, {}, CommandError(
            "invalid_argument", "invalid argument: command syntax",
            hint=f"inspect claudlobby {' '.join(words)} --help"))
        emit(result, json_output=json_output)
        self.exit(2)
