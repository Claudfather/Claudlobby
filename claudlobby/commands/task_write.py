"""Public task mutations over the durable task and message owners."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import os
import re
import sqlite3
import sys

from ..activation_state import ActivationError
from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible
from ..request_ids import canonical_request_id
from ..task_operations import UNSPECIFIED_ASSIGNMENT
from ..application_tasks import (_reference, _text, _committed_notification,
                                 _recording_failure, task_outcome)


def _optional(value: str | None, field: str, pattern: str) -> str | None:
    if value is not None and (not isinstance(value, str) or not re.fullmatch(pattern, value)):
        raise CommandFailure("invalid_argument", f"invalid {field}")
    return value


def _body(path: str | None) -> str | None:
    if path is None:
        return None
    from ..plane.registries import FIELD_POLICY

    file = Path(path).expanduser()
    try:
        if not file.is_file():
            raise OSError("not a regular file")
        cap = FIELD_POLICY[("work_item", "body")]["cap"]
        with file.open("rb") as stream:
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise CommandFailure("invalid_argument",
                                 f"task body is over the limit of {cap} bytes; shorten it or link to the rest")
        if b"\x00" in raw:
            raise CommandFailure("invalid_argument", "task body must be text without null bytes")
        return raw.decode("utf-8")
    except (UnicodeError, ValueError) as exc:
        raise CommandFailure("invalid_argument", "task body must be UTF-8 text") from exc
    except OSError as exc:
        raise CommandFailure("invalid_argument", "task body file is unavailable") from exc


def _deadline(value: str | None) -> str | None:
    if value is None or value == "none":  # omitted: fleet default; none: open-ended
        return value
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value):
        raise CommandFailure("invalid_argument", "--expected-by requires RFC3339 with a timezone")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "--expected-by is not a valid instant") from exc
    return value


def _inputs(args) -> dict:
    canonical_request_id(args.request_id)
    if args.public_command == "task.feedback":
        from ..message_payload import MessageBody, MessagePayloadError
        from ..plane.ids import ID_PATTERNS

        try:
            body = MessageBody.from_input(args.text)
        except MessagePayloadError as exc:
            raise CommandFailure("invalid_argument", str(exc)) from exc
        may_be_none = getattr(args, "left_out", False)  # then the command finds it, once it knows who calls
        if not (args.actor is None and may_be_none) and (
                not isinstance(args.actor, str) or not re.fullmatch(r"human:[^\s:/]+", args.actor)):
            raise CommandFailure("invalid_argument", "--actor requires an existing local human: alias")
        expected = "none" if args.expected_assignment is None and may_be_none else args.expected_assignment
        if expected != "none" and (not isinstance(expected, str)
                or not re.fullmatch(ID_PATTERNS["assignment"], expected)):
            raise CommandFailure("invalid_argument", "--expected-assignment requires a canonical assignment or none")
        return {"task_id": _reference(args.task_id, "TASK_ID"), "body": body,
                "expected_assignment_id": None if expected == "none" else expected}
    if args.public_command == "task.admit":
        return {"title": _text(args.title, "--title"), "body": _body(args.body_file),
                "repo": _optional(args.repo, "--repo", r"[^/\s]+/[^/\s]+"),
                "project_key": _optional(args.project, "--project", r"[a-z][a-z0-9-]*"),
                "workstream_id": _optional(args.workstream, "--workstream", r"\S+"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.assign":
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "bot_id": _optional(args.bot, "--bot", r"[A-Za-z0-9_-]+"),
                "expected_by": _deadline(args.expected_by),
                "checkin_id": _optional(args.checkin, "--checkin", r"ck_[0-9a-f]{32}"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.withdraw":
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "reason": _text(args.reason, "--reason"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.move":
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "workstream_id": _optional(args.workstream, "--workstream", r"\S+"),
                "reason": _text(args.reason, "--reason"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.escalate":
        from ..task_queries import TaskQueryError
        from ..task_questions import question_choices
        try:
            choices = question_choices(args.choice, args.recommended)
        except TaskQueryError as exc:
            raise CommandFailure("invalid_argument", str(exc)) from exc
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "question": _text(args.question, "--question"), "choices": choices,
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.nudge":
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "reason": _text(args.reason, "--reason"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "task.reassign":
        return {"task_id": _reference(args.task_id, "TASK_ID"),
                "bot_id": _optional(args.bot, "--bot", r"[A-Za-z0-9_-]+"),
                "reason": _text(args.reason, "--reason"),
                "expected_by": _deadline(args.expected_by),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command == "assignment.reschedule":
        return {"assignment_id": _reference(args.assignment_id, "ASSIGNMENT_ID"),
                "expected_by": _deadline(args.expected_by),
                "reason": _text(args.reason, "--reason"),
                "by": _optional(args.by, "--by", r"(?:human:[^\s:/]+|bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)")}
    if args.public_command in _REPORTS:
        from ..report_payload import ReportPayload, one_pull_request

        verb = args.public_command.split(".", 1)[1]
        field = "summary" if verb in ("progress", "complete") else "reason"
        report = ReportPayload(_REPORTS[args.public_command],
                               **{field: _text(getattr(args, field), "--" + field)},
                               percent=args.percent, pr_url=one_pull_request(args.pr), pr_role=args.pr_role,
                               artifacts=tuple(args.artifact), issues=tuple(args.issue),
                               skill=args.skill)
        return {"assignment_id": _reference(args.assignment_id, "ASSIGNMENT_ID"),
                "report": report}
    return {"assignment_id": _reference(args.assignment_id, "ASSIGNMENT_ID")}


# The reports that end the caller's assignment. Each asks for the caller's own
# compaction once its context is past the floor (#1053).
_CLOSES = {"assignment.complete", "assignment.fail", "assignment.return"}
_REPORTS = {"assignment.progress": "progress", "assignment.block": "blocked",
            "assignment.return": "blocked", "assignment.complete": "completed",
            "assignment.fail": "failed"}


def _report_envelope(result, route, report) -> str:
    # The typed report's JSON escaping keeps authored text inside one data
    # value; the task/assignment/message header is generated from frozen IDs.
    return ("[Claudlobby linked report]\n"
            f"Message: {result.message_id}\nFrom: {route.caller.alias}\n"
            f"To: {route.peer.alias}\nTask: {result.task_id}\n"
            f"Assignment: {result.assignment_id}\nReport: {report.to_body()}")


def _task_output(result, *, fleet_name, release_id, notification_data=None, provenance=None):
    outcome = task_outcome(result, fleet_name=fleet_name, release_id=release_id,
                           notification_data=notification_data, provenance=provenance)
    data = outcome.data
    lines = (f"{result.task_id}\t{result.assignment_id or '-'}\t{result.task.state}\t"
             f"recording={data['recording']}\tdelivery={result.delivery}\t"
             f"notification={data['notification']}"
             + (f"\tcompaction_request={data['compaction_request']}"
                if "compaction_request" in data else ""),)
    return CommandOutput(data, release_id=release_id, lines=lines)


def nudge_bound_task(ctx, route, package, *, request_id, task_id, reason, by=None,
                     expected_assignment_id=UNSPECIFIED_ASSIGNMENT, admit_read=None):
    """CLI rendering of the shared nudge outcome."""
    from ..application_tasks import nudge_bound_task as nudge

    result = nudge(ctx, route, package, request_id=request_id, task_id=task_id,
                   reason=reason, by=by, expected_assignment_id=expected_assignment_id,
                   admit_read=admit_read)
    data = result.data
    return CommandOutput(data, release_id=result.release_id, lines=(
        f"{data['task_id']}\t{data['assignment_id'] or '-'}\t{data['state']}\t"
        f"recording={data['recording']}\tdelivery={data['delivery']}\t"
        f"notification={data['notification']}",))


def feedback_bound_task(ctx, route, package, *, request_id, task_id, body,
                        expected_assignment_id, admit_read=None):
    """CLI rendering of the shared feedback outcome."""
    from ..application_tasks import feedback_bound_task as feedback
    from .task_left_out import comment_outcome

    result = feedback(ctx, route, package, request_id=request_id, task_id=task_id,
                      body=body, expected_assignment_id=expected_assignment_id,
                      admit_read=admit_read)
    return CommandOutput(result.data, release_id=result.release_id,
                         lines=(comment_outcome(result.data, ctx.context.fleet.manager),))


def _comment(args, ctx, route, package, values) -> CommandOutput:
    """``task feedback``, with what a person left out filled in, and for a person in words. A program's answer stays."""
    from . import task_left_out as left_out

    lead, whose = ctx.context.fleet.manager, ""
    if args.expected_assignment is None:
        values["expected_assignment_id"], said = left_out.holder(ctx, values["task_id"])
        whose = " " + said
    again = left_out.command(args, ctx.context.fleet.name, "task", "feedback", values["task_id"], "--actor", args.actor,
                             "--expected-assignment", values["expected_assignment_id"] or "none", f"--text={args.text}")
    if getattr(args, "left_out", False):
        print(left_out.recording(f"comment as {visible(args.actor)}.{whose}", again), file=sys.stderr, flush=True)
    try:
        return feedback_bound_task(ctx, route, package, request_id=args.request_id, **values)
    except CommandFailure as exc:
        if args.json or "recording" not in exc.data:
            raise
        uncertain = exc.data["recording"] != "committed" or exc.error.code == "notification_unverified"
        raise CommandFailure(exc.error.code, left_out.comment_outcome(exc.data, lead), data=exc.data,
                             hint=left_out.once_more(again) if uncertain else None, release_id=exc.release_id) from exc


def dispatch(args) -> CommandOutput:
    from ..compact_request import request_at_close
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_context import MessageContextError, resolve_message_route
    from ..operation_context import (OperationContextError, OperationContextUnavailableError,
                                     bind_task_context, resolve_operation_scope, resolve_task_mutation_context)
    from ..paths import InvalidPathSelector
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..report_payload import ReportPayloadError
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError
    from ..runtime_admission import (RuntimeIdentity, mutation_admission,
                                     runtime_release_id, runtime_provenance, runtime_route_matches)
    from .message_write import _bound_release
    from ..task_operations import (TaskRecordingError, accept, admit, assign, block,
                                   complete, escalate, fail, move, progress, reassign,
                                   reschedule, return_assignment, withdraw)
    from ..task_queries import TaskQueryError
    from ..task_state import TaskStateError

    release_id = None
    fleet_name = None
    notification_data = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no task mutations")
        values = _inputs(args)
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if args.public_command == "task.feedback" and (origin is not None or any(
                key in os.environ for key in ("FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT", "BOT_SERVICE",
                                               "CLAUDLOBBY_RELEASE_ID", "CLAUDLOBBY_NATIVE_ADMITTED"))):
            # Fleet timers and admitted native children can have no bot origin.
            # These routing carriers cannot borrow a human; marker presence is
            # refused defensively even when empty, never used as action authority.
            raise CommandFailure("conflict", "task feedback requires an explicit local human caller")
        fleet_name = selected.fleet.name
        if selected.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no task mutations")
        bound_release = _bound_release(selected.paths.package, generated=origin is not None)
        root = selected.paths.root
        with mutation_admission(root, identity=RuntimeIdentity.current(),
                                expected_release=bound_release) as release:
            release_id = runtime_release_id(release)
            if args.public_command == "task.feedback" and args.actor is None:
                from .task_left_out import only_person
                args.actor = only_person(args, root, fleet_name)
            ctx = (bind_task_context(selected, operator_alias=args.actor)
                   if args.public_command == "task.feedback" else
                   resolve_task_mutation_context(root=root, fleet=selected.fleet.name,
                                                 package=selected.paths.package))
            if args.public_command in _REPORTS or args.public_command in {"task.nudge", "task.feedback"}:
                if args.public_command in _REPORTS and (origin is None or origin.bot_id is None):
                    raise CommandFailure("conflict", "linked assignment reports require a generated bot caller",
                                         release_id=release_id)
                route = resolve_message_route(selected.fleet.manager, root=root,
                                              fleet=selected.fleet.name,
                                              package=selected.paths.package,
                                              caller_context=ctx if origin is None else None)
                if (not runtime_route_matches(release, route) or route.host_uid != ctx.host_uid
                        or route.selected_fleet_uid != ctx.fleet_uid
                        or route.caller_fleet_uid != ctx.caller_fleet_uid
                        or route.caller != ctx.caller
                        or route.peer != ctx.bots[selected.fleet.manager]
                        or route.manager != route.peer):
                    raise CommandFailure("conflict", "manager route differs from active task identities",
                                         release_id=release_id)
            if args.public_command in _REPORTS:
                reporters = {"assignment.progress": progress, "assignment.block": block,
                             "assignment.return": return_assignment,
                             "assignment.complete": complete, "assignment.fail": fail}
                result = reporters[args.public_command](ctx, args.request_id, values["assignment_id"],
                                                        values["report"], route=route.receipt_binding())
                # After the commit and before the notification, whose failure must not lose it.
                closed = ({"compaction_request": request_at_close(
                    origin.paths, origin.fleet, origin.bot_id,
                    assignment_id=result.assignment_id, request_id=args.request_id)}
                    if args.public_command in _CLOSES else {})
                notification_data = _committed_notification(
                    ctx, route, selected.paths.package, result,
                    _report_envelope(result, route, values["report"]),
                    retry_uncertain=args.retry_uncertain)
                notification_data.update(closed)
            elif args.public_command == "task.feedback":
                return _comment(args, ctx, route, selected.paths.package, values)
            elif args.public_command == "task.nudge":
                return nudge_bound_task(ctx, route, selected.paths.package,
                    request_id=args.request_id, task_id=values["task_id"],
                    reason=values["reason"], by=values["by"])
            elif args.public_command == "task.admit":
                result = admit(ctx, args.request_id, **values)
            elif args.public_command == "task.assign":
                result = assign(ctx, args.request_id, values.pop("task_id"), **values)
            elif args.public_command == "task.withdraw":
                result = withdraw(ctx, args.request_id, values.pop("task_id"), **values)
            elif args.public_command == "task.move":
                result = move(ctx, args.request_id, values.pop("task_id"), **values)
            elif args.public_command == "task.escalate":
                result = escalate(ctx, args.request_id, values.pop("task_id"), **values)
            elif args.public_command == "task.reassign":
                result = reassign(ctx, args.request_id, values.pop("task_id"), **values)
            elif args.public_command == "assignment.reschedule":
                result = reschedule(ctx, args.request_id, values.pop("assignment_id"), **values)
            else:
                result = accept(ctx, args.request_id, values["assignment_id"])
        return _task_output(result, fleet_name=fleet_name, release_id=release_id,
                            notification_data=notification_data, provenance=runtime_provenance(release))
    except CommandFailure:
        raise
    except ReportPayloadError as exc:
        # The payload's own reason names the field and the rule, never the value (#2933).
        raise CommandFailure("invalid_argument", f"invalid linked report fields: {exc}",
                             release_id=release_id) from exc
    except TaskRecordingError as exc:
        # nudge_bound_task translates its own recording failure.
        raise _recording_failure(exc, fleet_name=fleet_name, release_id=release_id,
                                 notification=args.public_command in _REPORTS) from exc
    except (OperationContextUnavailableError, PendingMigrationError, DowngradeError,
            sqlite3.Error, OSError) as exc:
        raise CommandFailure("unavailable", "task identity or storage is unavailable",
                             retryable=args.public_command != "task.feedback", release_id=release_id) from exc
    except (ReceiptConflict, ReceiptBusy) as exc:
        raise CommandFailure("conflict", "task request conflicts with recorded history or another caller",
                             release_id=release_id) from exc
    except ReceiptError as exc:
        raise CommandFailure("invalid_argument", "task request receipt is invalid",
                             release_id=release_id) from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), hint=exc.hint,
                             retryable=exc.retryable and args.public_command != "task.feedback",
                             release_id=release_id) from exc
    except (ActivationError, PlanError, OperationContextError, MessageContextError, BotNotFoundError,
            TaskStateError) as exc:
        raise CommandFailure("conflict", "active task scope or state is incomplete",
                             hint="inspect claudlobby host update status" if isinstance(exc, ActivationError) else None,
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid task root or fleet selector") from exc
