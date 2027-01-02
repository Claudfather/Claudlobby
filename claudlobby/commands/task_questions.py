"""``task question``: read, answer or take back a question a bot asked a person."""

from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import sqlite3
import sys

from ..activation_state import ActivationError
from ..caller_markers import ANY_FLEET_SETTING, carries
from ..command_result import CommandFailure, CommandOutput
from ..plain_words import visible
from ..task_questions import choices_data, chosen

_STATES = {"waiting": "It waits for an answer.", "answered": "Answered by {by}.", "withdrawn": "Taken back by {by}.",
           "task_ended": "The task has ended.", "passed": "The task moved on, so it no longer waits."}
_TOLD = {True: "Your answer is saved, and {bot} has it.",
         False: "Your answer is saved. {bot} does not have it yet. It goes out once {bot} is running and its input box is empty.",
         "held": "Your answer is saved. {bot} is restarting for an update and gets it when it is back.",
         "unknown": "Your answer is saved. Nothing confirms yet that {bot} got it.",
         "cannot_send": "Your answer is saved, but it can't be sent to {bot} any more. Send the team a message instead.",
         "access_removed": "Your answer is saved. It was not sent, because the permission it was given under was removed.",
         "task_ended": "Your answer is saved. The task has ended, so it is not sent to {bot}."}
#: Nothing but this command can send the answer: the team's records keep no words, or no note could be written.
_ONLY_HERE = "Your answer is saved, but {bot} did not get it. Start {bot}, then run {again}"
_LOGGED = {True: "received", False: "not sent, tried again", "held": "held for an update's restart",
           "unknown": "sent, not confirmed", "cannot_send": "can't be sent any more",
           "access_removed": "not sent, its permission was removed", "task_ended": "not sent, its task has ended", "unread": "not looked at now, tried again"}
_NOT_CONFIRMED = "You did not type ANSWER, so nothing was recorded."


def _data(question):
    end, asker = question.end, question.asker
    return {"question_id": question.question_id, "task_id": question.task_id, "asked_at": question.asked_at,
            "asker_uid": asker and asker.uid, "asker_alias": asker and asker.alias, "question": question.question,
            "state": question.state, "ended_by": end and asdict(end.by), "ended_at": end and end.at,
            "answer": end and end.text, "answer_withheld": bool(end and end.withheld),
            "choices": choices_data(question.choices), "chosen": chosen(question)}


def _lines(question):
    by = question.end.by.alias if question.end else ""
    lines = [f"Question {question.question_id} on task {question.task_id}, from "
             + (question.asker.alias if question.asker else "a bot that nothing here proves"),
             visible(question.question) or "The words are not kept.",
             *(f"  {number}. {visible(one.name)}{' (recommended)' if one.recommended else ''}"
               f"{': ' + visible(one.line) if one.line else ''}" for number, one in enumerate(question.choices, 1)),
             _STATES[question.state].format(by=by)]
    if question.state == "answered":
        lines.append("The answer's words are not kept." if question.end.withheld else visible(question.end.text))
    return tuple(lines)


def _words(args):
    """The answer as typed, or as the file has it. None when a choice is taken and nothing is added to it."""
    from ..task_questions import answer_words
    from .message_write import _body

    if args.text is not None:
        return answer_words(args.text)
    if args.file is None:
        if args.choice is None:
            raise CommandFailure("invalid_argument", "An answer needs --choice, --text or --file.")
        return None
    try:
        return answer_words(_body(args).text)
    except CommandFailure as exc:
        raise CommandFailure(exc.error.code, "The file given with --file is missing, is empty, is not UTF-8 text, "
                             "or is too long for an answer.") from exc


def tick(args) -> int:
    """The every-minute job's step for one team (keepalive-all.sh): send the answers that wait for their bot, and tell the
    lead of a bot that left."""
    from ..command_result import execute
    return execute("task.question.send", lambda: _send_waiting(args), json_output=False)


def _send_waiting(args):
    from ..activation_identity import read_current_identity_bindings
    from ..application_questions import send_waiting_answers
    from ..bot_left import tell_lead
    from ..operation_context import OperationContextError, resolve_operation_scope
    from ..runtime_admission import RuntimeIdentity, bound_runtime_release, mutation_admission

    try:
        selected, _origin = resolve_operation_scope(root=args.root, fleet=args.tick_fleet)
        root, package = selected.paths.root, selected.paths.package
        expected = bound_runtime_release(package, generated=True)
        with mutation_admission(root, identity=RuntimeIdentity.current(), expected_release=expected):
            bindings = read_current_identity_bindings(root, selected.fleet.name, package=package)
            sent, told = send_waiting_answers(selected, bindings), tell_lead(selected, bindings)
    except (ActivationError, OperationContextError) as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    return CommandOutput({"answers": [{"question_id": item, "bot": bot, "notified": came} for item, bot, came in sent]},
                         lines=(*(f"answers: {item} to {bot}: {_LOGGED[came]}" for item, bot, came in sent), *told)
                         or ("answers: none went out",))


def dispatch(args):
    from ..activation_identity import read_current_identity_bindings
    from ..active_config import runtime_read_stamp
    from ..application_questions import answer_and_tell, answer_reached, bot_for, runs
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
    from ..task_questions import (QuestionClosedError, answer_words, choice_words, keeps_words, read_question,
                                  withdraw_question)
    from ..task_state import TaskStateError
    from . import task_left_out as left_out
    from .host_owner import _approve, _terminal

    release_id, verb = None, args.question_action
    again = None  # the whole command, where the person left the request ID out: only this line knows it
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
                if args.choice is not None:
                    text = answer_words(choice_words(question, args.choice, text))
                terminal.write("\n".join((*_lines(question), "Your answer:", visible(text))) + "\n")
                try:
                    _approve(terminal, "ANSWER")
                except (CommandFailure, EOFError, KeyboardInterrupt) as exc:
                    raise CommandFailure("conflict", _NOT_CONFIRMED) from exc
                if getattr(args, "left_out", False):
                    words = ((*(("--choice", str(args.choice)) if args.choice is not None else ()),
                              *((f"--text={args.text}",) if args.text is not None else
                                ("--file", str(Path(args.file).expanduser().absolute())) if args.file is not None else ())))
                    again = left_out.command(args, selected.fleet.name, "task", "question", "answer", args.question_id, *words)
                    terminal.write("\n" + left_out.recording("answer.", again) + "\n\n")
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
                if not keep and question.state == "waiting" and not runs(selected, bot := bot_for(ctx, question)):
                    raise CommandFailure("conflict", f"Start the team first. This team's records keep no words, so "
                                         f"an answer can't wait for {bot}. Nothing was recorded.")
                result, bot, notified, later = answer_and_tell(ctx, package, args.request_id, question,
                                                               text=text, keep_words=keep)
                line = (_ONLY_HERE if notified is False and not later else _TOLD[notified]).format(
                    bot=bot, again="the same command again." if again is None else f"this:\n  {again}")
            return CommandOutput({**_data(result.question), "notified": notified,
                                  "request_id": args.request_id, "replayed": result.replayed,
                                  "recording": "committed", **runtime_provenance(release)},
                                 release_id=release_id, lines=(line,))
    except CommandFailure:
        raise
    except TaskRecordingError as exc:
        raise CommandFailure("unavailable", str(exc), release_id=release_id, hint=again and left_out.once_more(again),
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
                             hint=again and left_out.once_more(again), release_id=release_id) from exc
