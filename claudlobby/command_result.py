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
_PUBLIC = {("brief",): "brief", ("host", "releases"): "host.releases", ("host", "status"): "host.status",
           ("host", "list"): "host.list", ("host", "spec"): "host.spec",
           ("host", "add"): "host.add", ("host", "operator-stdio"): "host.operator-stdio",
           ("library", "list"): "library.list", ("library", "create"): "library.create",
           ("host", "env", "tiers"): "host.env.tiers", ("host", "cache", "warm"): "host.cache.warm",
           ("host", "boots"): "host.boots",
           ("host", "usage-reading", "record"): "host.usage-reading.record",
           ("host", "usage-reading", "show"): "host.usage-reading.show",
           ("host", "job", "list"): "host.job.list", ("host", "job", "show"): "host.job.show",
           ("host", "job", "run"): "host.job.run", ("host", "job", "status"): "host.job.status",
           ("host", "supervision", "reap-orphans"): "host.supervision.reap-orphans",
           ("host", "supervision", "failed"): "host.supervision.failed",
           ("host", "credentials", "reconcile"): "host.credentials.reconcile",
           ("host", "credentials", "check"): "host.credentials.check",
           ("host", "channels", "check"): "host.channels.check",
           ("host", "channels", "approve"): "host.channels.approve",
           ("host", "github-app", "setup"): "host.github-app.setup",
           ("host", "github-app", "token"): "host.github-app.token",
           ("host", "repos", "pull"): "host.repos.pull",
           ("host", "update", "runtime"): "host.update.runtime",
           ("host", "update", "siblings"): "host.update.siblings",
           ("host", "update", "history"): "host.update.history",
           ("host", "setup"): "host.setup", ("host", "doctor"): "host.doctor", ("fleet", "setup"): "fleet.setup", ("fleet", "add"): "fleet.add",
           ("host", "activate"): "host.activate", ("host", "repair-start"): "host.repair-start",
           ("host", "repair-after-reset"): "host.repair-after-reset",
           ("host", "abort-adoption"): "host.abort-adoption",
           ("config", "bots"): "config.bots",
           ("config", "validate"): "config.validate",
           ("config", "plan"): "config.plan", ("config", "explain"): "config.explain",
           ("config", "diff"): "config.diff", ("migration", "plan"): "migration.plan",
           ("migration", "status"): "migration.status",
           **{("migration", name): f"migration.{name}" for name in
              ("workstreams", "workstream-backfill")},
           ("fleet", "reports", "submit"): "fleet.reports.submit",
           ("fleet", "reports", "list"): "fleet.reports.list",
           ("fleet", "reports", "ack"): "fleet.reports.ack",
           ("checkin", "list"): "checkin.list", ("checkin", "show"): "checkin.show",
           ("checkin", "record"): "checkin.record",
           ("checkin", "selection", "verify"): "checkin.selection.verify",
           ("checkin", "selection", "focus-refs"): "checkin.selection.focus-refs"}
_PUBLIC.update({(domain, verb): f"{domain}.{verb}" for domain, verbs in (
    ("canary", ("up", "down", "list", "servers", "crash", "clear", "tick")),
    ("context", ("show",)), ("bot", ("list", "show", "capabilities", "status", "session", "logs", "usage", "start", "stop", "restart", "handoff", "interrupt", "compact", "leave-alone", "move", "add", "create", "remove")),
    ("fleet", ("list", "show", "status", "logs", "uptime", "utilization", "inbox", "usage", "start", "stop", "restart", "reconcile", "reload", "pulse", "notify", "move", "pause", "resume")), ("project", ("list", "show", "merge", "look", "bring-back", "take-latest")),
    ("task", ("list", "show", "reviews", "admit", "assign", "withdraw", "reassign", "escalate", "nudge", "move", "feedback")),
    ("assignment", ("show", "deliver", "reschedule", "accept", "progress", "block", "return", "complete", "fail")),
    ("message", ("show", "receipt", "wait", "send", "reply")),
    ("request", ("show", "pending")),
    ("workstream", ("list", "show", "open", "progress", "renew", "block", "unblock", "close", "prune")),
    ("event", ("list", "show"))) for verb in verbs})
_PUBLIC.update({("bot", "automation", action): f"bot.automation.{action}"
                for action in ("status", "pause", "resume", "record")})
_PUBLIC.update({("task", "permission", action): f"task.permission.{action}"
                for action in ("request", "show", "check", "approve", "decline", "revoke")})
_PUBLIC.update({("task", "question", action): f"task.question.{action}" for action in ("show", "answer", "withdraw")})
_PUBLIC.update({("connector", "keys", action): f"connector.keys.{action}" for action in ("set", "remove", "list", "test")})
_PUBLIC.update({("host", "backup", action): f"host.backup.{action}"
                for action in ("create", "inspect", "restore")})
_PUBLIC.update({("host", "owner", action): f"host.owner.{action}"
                for action in ("status", "connect", "disconnect", "initialize", "confirm", "revoke", "serve", "bind-source",
                               "allow-messages", "revoke-messages", "allow-nudges", "revoke-nudges",
                               "allow-feedback", "revoke-feedback", "allow-answers", "revoke-answers",
                               "allow-permissions", "revoke-permissions", "allow-mission", "revoke-mission")})
_PUBLIC.update({("plane", action): f"plane.{action}" for action in
                ("doctor", "emit", "emit-batch", "expire", "status", "spool", "prune", "registry")})
_PUBLIC.update({("config", "mission", action): f"config.mission.{action}"
                for action in ("read", "history", "preview", "recompose", "status")})
_invocation = ContextVar("public_cli_invocation", default=(None, False))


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


def _command_from_argv(tokens: list[str]) -> str | None:
    """Recognize only literal grammar, skipping values of existing root options."""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("--root", "--fleet", "--host"):
            index += 2
            continue
        if token.startswith(("--root=", "--fleet=", "--host=")) or token in (
                "--seed", "-v", "--verbose", "--json"):
            index += 1
            continue
        if token in {part[0] for part in _PUBLIC}:
            return _PUBLIC.get(tuple(tokens[index:index + 3]),
                               _PUBLIC.get(tuple(tokens[index:index + 2]), token))
        return None
    return None



_PUBLIC.update({("host", "owner", action): "host.owner." + action
                for action in ("allow-setup", "setup-status", "revoke-setup")})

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
        reset = _invocation.set((_command_from_argv(tokens), "--json" in tokens))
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
        command, json_output = _invocation.get()
        if command is None:
            return super().error(message)
        # argparse's message can quote arbitrary argument values. Fixed wording
        # and an exact help route preserve the syntax contract without leaking.
        result = CommandResult(False, command, None, None, {}, CommandError(
            "invalid_argument", "invalid argument: command syntax",
            hint=f"inspect claudlobby {command.replace('.', ' ')} --help"))
        emit(result, json_output=json_output)
        self.exit(2)
