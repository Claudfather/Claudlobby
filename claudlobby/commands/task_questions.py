"""``task question``: read, answer or take back a question a bot asked a person."""

from contextlib import closing
from dataclasses import asdict
import sqlite3
import sys

from ..activation_state import ActivationError
from ..caller_markers import ANY_FLEET_SETTING, carries
from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible

_STATES = {"waiting": "It waits for an answer.", "answered": "Answered by {by}.", "withdrawn": "Taken back by {by}.",
           "task_ended": "The task has ended.", "passed": "The task moved on, so it no longer waits."}
_TOLD = {True: "Your answer is saved, and {bot} has it.",
         False: "Your answer is saved, but {bot} did not get it. Start {bot}, then run the same command again.",
         "held": "Your answer is saved. {bot} is restarting for an update and gets it when it is back.",
         "unknown": "Your answer is saved. Nothing confirms yet that {bot} got it.",
         "cannot_send": "Your answer is saved, but it can't be sent to {bot} any more. Send the team a message instead."}
_NOT_CONFIRMED = "You did not type ANSWER, so nothing was recorded."


def _data(question):
    end, asker = question.end, question.asker
    return {"question_id": question.question_id, "task_id": question.task_id, "asked_at": question.asked_at,
            "asker_uid": asker and asker.uid, "asker_alias": asker and asker.alias, "question": question.question,
            "state": question.state, "ended_by": end and asdict(end.by), "ended_at": end and end.at,
            "answer": end and end.text, "answer_withheld": bool(end and end.withheld)}


def _lines(question):
    by = question.end.by.alias if question.end else ""
    lines = [f"Question {question.question_id} on task {question.task_id}, from "
             + (question.asker.alias if question.asker else "a bot that nothing here proves"),
             visible(question.question) or "The words are not kept.", _STATES[question.state].format(by=by)]
    if question.state == "answered":
        lines.append("The answer's words are not kept." if question.end.withheld else visible(question.end.text))
    return tuple(lines)


def _runs(selected, bot):
    from ..status import _check_tmux_sessions
    return bot in _check_tmux_sessions(selected.fleet, selected.paths, bots=(bot,))


def _words(args):
    """The answer as typed, or as the file has it."""
    from ..task_questions import answer_words
    from .message_write import _body

    if args.text is not None:
        return answer_words(args.text)
    try:
        return answer_words(_body(args).text)
    except CommandFailure as exc:
        raise CommandFailure(exc.code, "The file can't be read, is empty, or is too long for an answer.") from exc


def dispatch(args):
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..application_questions import answer_and_tell, answer_reached, recipient
    from ..config_plan import PlanError
    from ..operation_context import (OperationContextError, resolve_operation_scope,
                                     resolve_task_mutation_context)
    from ..plane.db import connect_ro, db_file
    from ..plane.emit_api import CaptureConfigError
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError, require_current_schema
    from ..request_ids import canonical_request_id
    from ..request_receipts import ReceiptError
    from ..runtime_admission import (RuntimeIdentity, bound_runtime_release, mutation_admission,
                                     runtime_provenance, runtime_release_id)
    from ..task_operations import TaskRecordingError
    from ..task_queries import TaskQueryError
    from ..task_questions import QuestionClosedError, keeps_words, read_question, withdraw_question
    from ..task_state import TaskStateError
    from .host_owner import _approve, _terminal

    release_id, verb = None, args.question_action
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no questions")
        if verb != "show":
            canonical_request_id(args.request_id)
        text = _words(args) if verb == "answer" else None
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        root, package = selected.paths.root, selected.paths.package

        def read():
            """The question, and whether the bot has its answer."""
            bindings = read_current_identity_bindings(root, selected.fleet.name, package=package)
            with closing(connect_ro(db_file(root))) as conn:
                conn.execute("BEGIN")
                require_current_schema(conn)
                question = read_question(conn, args.question_id, root=root, host_uid=bindings["host_uid"],
                                         fleet_uid=bindings["fleet_uid"])
                told = (answer_reached(conn, root, bindings["fleet_uid"], question.end)[0]
                        if question.state == "answered" else None)
            return question, told

        if verb == "show":
            selection = runtime_read_stamp(root, package=package)
            if selection is None:
                raise CommandFailure("conflict", "no active host selection")
            release_id = selection.release_id
            question, told = read()
            selection.check(root, package=package, message="host selection changed during the read")
            return CommandOutput({**_data(question), "notified": told, **selection.provenance},
                                 release_id=release_id, lines=_lines(question))

        if verb == "answer" and (origin is not None or carries((*ANY_FLEET_SETTING, "CLAUDLOBBY_RELEASE_ID"))):
            raise CommandFailure("conflict", "a question is answered by a person, not by a bot or a timer")
        if verb == "withdraw" and (origin is None or origin.bot_id is None):
            raise CommandFailure("conflict", "only a bot of the team can take a question back")
        expected = bound_runtime_release(package, generated=origin is not None)
        stamp = None
        if verb == "answer":
            if not sys.stdin.isatty():
                raise CommandFailure("conflict", "Only a person at this computer's own terminal can answer. "
                                     "Run the command there.")
            with _terminal(root) as terminal:
                with mutation_admission(root, identity=RuntimeIdentity.current()) as release:
                    expected = release_id = runtime_release_id(release)
                    stamp = runtime_read_stamp(root, package=package)
                    question, _told = read()
                if question.state != "waiting" and (question.end is None
                                                    or question.end.request_id != args.request_id):
                    raise QuestionClosedError(question)
                terminal.write("\n".join((*_lines(question), "Your answer:", visible(text))) + "\n")
                try:
                    _approve(terminal, "ANSWER")
                except (CommandFailure, EOFError, KeyboardInterrupt) as exc:
                    raise CommandFailure("conflict", _NOT_CONFIRMED) from exc
        with mutation_admission(root, identity=RuntimeIdentity.current(), expected_release=expected) as release:
            release_id = runtime_release_id(release)
            if stamp is not None:
                stamp.check(root, package=package, message="runtime changed during confirmation; look at it again")
            ctx = resolve_task_mutation_context(root=root, fleet=selected.fleet.name, package=package)
            if verb == "withdraw":
                result = withdraw_question(ctx, args.request_id, args.question_id)
                notified, line = None, "The question is taken back."
            else:
                keep = keeps_words(ctx)
                if not keep and question.state == "waiting" and not _runs(selected, bot := recipient(ctx, question)):
                    raise CommandFailure("conflict", f"Start the team first. This team's records keep no words, so "
                                         f"an answer can't wait for {bot}. Nothing was recorded.")
                result, bot, notified = answer_and_tell(ctx, package, args.request_id, args.question_id,
                                                        text=text, keep_words=keep)
                line = _TOLD[notified].format(bot=bot)
            return CommandOutput({**_data(result.question), "notified": notified,
                                  "request_id": args.request_id, "replayed": result.replayed,
                                  "recording": "committed", **runtime_provenance(release)},
                                 release_id=release_id, lines=(line,))
    except CommandFailure:
        raise
    except TaskRecordingError as exc:
        raise CommandFailure("unavailable", str(exc), release_id=release_id,
                             data={"recording": exc.recording, "request_id": exc.request_id}) from exc
    except QuestionClosedError as exc:
        raise CommandFailure("conflict", str(exc), release_id=release_id,
                             data={"state": exc.question.state, "question_id": exc.question.question_id}) from exc
    except CaptureConfigError as exc:
        raise CommandFailure("unavailable", "This team's privacy setting can't be read, so nothing was recorded.",
                             release_id=release_id) from exc
    except TaskQueryError as exc:
        raise CommandFailure(exc.code, str(exc), release_id=release_id) from exc
    except (ActivationError, ReceiptError, TaskStateError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", str(exc), release_id=release_id) from exc
    except (OSError, sqlite3.Error, PendingMigrationError, DowngradeError) as exc:
        raise CommandFailure("unavailable", "question storage or active identity is unavailable",
                             release_id=release_id) from exc
