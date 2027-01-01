"""Dependency-light registration for the first canonical task mutations."""

from importlib import import_module
import sys

from ..command_result import CommandFailure, execute, missing

_DEADLINE_HELP = ("RFC3339 deadline, or 'none' for open-ended; omitted freezes now plus the "
                  "fleet manager's observability.dispatch_deadline (default 86400s, 0 open-ended)")

# The page `assignment progress --help` prints (#2546). The 45 minutes and the 24 hours are the matcher's
# DEFAULT_PROGRESS_GRACE_S and DEFAULT_OVERDUE_MAX_AGE_S, pinned by tests/test_assignee_attention.py.
_PROGRESS_HELP = ("Record that you are working on the assignment, with what is done and what is next, then notify "
                  "the fleet manager. This is the report the deadline watch reads: in claudlobby brief, an "
                  "assignment past its deadline reads overdue, or orphaned when your session restarted after the "
                  "dispatch, until you report; for the 45 minutes after a report (the default) it reads past_due. "
                  "More than 24 hours after the dispatch (the default) or, once the manager has moved the deadline, "
                  "after the move or the new deadline, whichever is later, it reads past_due with or without a "
                  "report. complete, fail and return end the assignment. block does not clear the watch.")

_REVIEW_HELP = ("Posts your review as a signed comment on the pull request, files your reviewed report with its address, and "
                "sets the commit status \"Team review\" from what claudlobby task reviews then resolves: failure while any "
                "reviewer's newest verdict asks for changes, success for your approval, and pending when nothing here says "
                "who opened the pull request. It never gives GitHub's own approval, and a bot can set this status itself, "
                "the reviewed bot included: only a person's own approval on GitHub is independent. Run again, it finds what "
                "is already done and does only the rest.")

_FEEDBACK_HELP = ("Comment on a task, also one that has ended, as a person at this computer; the team's lead is told. It "
                  "reopens nothing: the lead decides what comes next. At a terminal the ID and --text are enough: "
                  "the command makes the request ID, takes the task's assignment as it stands and the one person on "
                  "record here, and says all three. With more people on record it names them and stops. Anywhere else, "
                  "and with --json, every option is needed.")


def _dispatch(args):
    module = (".task_permissions" if args.public_command.startswith("task.permission.") else
              ".task_questions" if args.public_command.startswith("task.question.") else
              ".assignment_delivery" if args.public_command == "assignment.deliver" else
              ".task_reviews" if args.public_command == "task.review" else
              ".task_recheck" if args.public_command == "task.recheck" else ".task_write")
    return execute(args.public_command,
                   lambda: import_module(module, __package__).dispatch(args),
                   json_output=args.json, request_id=getattr(args, "request_id", None))


def _decide(args):
    """``approve`` and ``decline``: at a terminal a person may leave out what the terminal can show and ask.
    Anywhere else, and with ``--json``, every value is needed, as for any other command. ``_terminal`` looks for
    a terminal again; here it comes first, so that the answer is the usage error it always was."""
    absent = [name for name, value in (("permission_id", args.permission_id), ("--request-id", args.request_id),
                                       ("--reason", args.reason), ("--scope-sha256", args.scope_sha256)) if value is None]
    if absent and (args.json or sys.stdin is None or not sys.stdin.isatty()):
        return _refuse(args, absent)
    return _dispatch(args)


def _refuse(args, absent):
    def refuse():
        raise CommandFailure("invalid_argument", f"invalid argument: {missing(absent)}",
                             hint=f"inspect claudlobby {args.public_command.replace('.', ' ')} --help")
    return execute(args.public_command, refuse, json_output=args.json)


def _id_and_words(args):
    """``task question answer`` and ``task feedback``: at a terminal the ID and the words are enough, and
    ``task_left_out`` finds the rest. Anywhere else, and with ``--json``, every value is needed, as for any other command."""
    absent = [name for name in ("--request-id", "--actor", "--expected-assignment")
              if getattr(args, name[2:].replace("-", "_"), "") is None]
    if absent and (args.json or sys.stdin is None or not sys.stdin.isatty()):
        return _refuse(args, absent)
    args.left_out = bool(absent)
    if args.request_id is None:
        from uuid import uuid4
        args.request_id = str(uuid4())
    return _dispatch(args)


def _deliver(args):
    """``assignment deliver``: only ``--show-notes``, which records and sends nothing, goes without a request ID."""
    return _refuse(args, ["--request-id"]) if args.request_id is None and not args.show_notes else _dispatch(args)


def _route(children, verb, command, help, description=None, func=_dispatch):
    parser = children.add_parser(verb, help=help, description=description)
    parser.add_argument("--json", action="store_true", help="One schema-1 result object")
    parser.add_argument("--request-id", required=func is _dispatch, metavar="UUID",
                        help="Caller-retained canonical UUID for this operation")
    parser.set_defaults(func=func, public_command=command)
    return parser


def add_report_flags(parser):
    parser.add_argument("--percent", type=int, metavar="0..100")
    parser.add_argument("--pr", action="append", metavar="URL",
                        help="The one pull request this report is about; --artifact and --issue may repeat")
    parser.add_argument("--pr-role", choices=("authored", "reviewed"))
    parser.add_argument("--artifact", action="append", default=[], metavar="URL")
    parser.add_argument("--issue", action="append", default=[], metavar="URL")
    parser.add_argument("--skill", metavar="NAME")


def _register_permissions(task_children):
    parser = task_children.add_parser("permission", help="Request and decide exact task permissions")
    children = parser.add_subparsers(dest="permission_action", required=True)
    helps = {"list": "List the requests waiting for a decision",
             "approve": "Say yes to a request, as a person at this computer; the bot that asked is told",
             "decline": "Say no to a request, as a person at this computer; the bot that asked is told"}
    for verb in ("request", "show", "list", "check", "approve", "decline", "revoke"):
        asks = verb in {"approve", "decline"}  # at a terminal: shows the request and asks for what is left out
        child = children.add_parser(verb, **({"help": helps[verb]} if verb in helps else {}),
                                    **({"description": helps[verb] + ". At a terminal nothing more is needed: it shows "
                                        "what waits, in full, and asks. Anywhere else every value below is."}
                                       if asks else {}))
        child.add_argument("--json", action="store_true")
        if verb != "list":
            child.add_argument("task_id" if verb == "request" else "permission_id", **({"nargs": "?"} if asks else {}))
        if verb not in {"show", "check", "list"}:
            child.add_argument("--request-id", required=not asks, metavar="UUID")
            child.add_argument("--reason", required=not asks, metavar="TEXT")
        if verb in {"request", "check"}:
            child.add_argument("--scope-file", required=True, metavar="JSON")
        if verb in {"approve", "decline", "revoke"}:
            child.add_argument("--scope-sha256", required=not asks,
                               help="Exact digest displayed by permission show")
        child.set_defaults(func=_decide if asks else _dispatch, public_command="task.permission." + verb)


def _register_questions(task_children):
    parser = task_children.add_parser("question", help="Read, answer or take back a question a bot asked a person")
    children = parser.add_subparsers(dest="question_action", required=True)
    for verb, help in (("show", "Show a question, and its answer if it has one"),
                       ("answer", "Answer it, as a person at this computer; the bot that asked is told"),
                       ("withdraw", "Take it back: for the bot that asked, or its team's lead")):
        child = children.add_parser(verb, help=help, description=help + ". At a terminal the ID and the words are "
                                    "enough: the command makes the request ID and prints it. Anywhere else, and with "
                                    "--json, --request-id is needed." if verb == "answer" else None)
        child.add_argument("--json", action="store_true", help="One schema-1 result object")
        child.add_argument("question_id", metavar="QUESTION_ID", help="The event ID of the question, from fleet inbox")
        if verb != "show":
            child.add_argument("--request-id", required=verb != "answer", metavar="UUID",
                               help="Caller-retained canonical UUID for this operation")
        if verb == "answer":
            child.add_argument("--choice", type=int, metavar="N",
                               help="Take one of the question's choices, by its number in `task question show`. "
                                    "--text or --file then adds something to it")
            words = child.add_mutually_exclusive_group()
            words.add_argument("--text", metavar="TEXT", help="The answer in your own words, up to 4,000 bytes")
            words.add_argument("--file", metavar="FILE", help="Read the answer from a UTF-8 file")
        child.set_defaults(func=_id_and_words if verb == "answer" else _dispatch, public_command="task.question." + verb)


def register_task_write_subparsers(task_children, assignment_children):
    _register_permissions(task_children)
    _register_questions(task_children)
    admitting = _route(task_children, "admit", "task.admit", "Admit unassigned fleet work")
    admitting.add_argument("--title", required=True, metavar="TEXT")
    admitting.add_argument("--body-file", metavar="FILE")
    admitting.add_argument("--repo", metavar="OWNER/REPO")
    admitting.add_argument("--project", metavar="KEY")
    admitting.add_argument("--workstream", metavar="ID",
                           help="Join this open workstream; without it, admit opens the task's own")
    admitting.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    assigning = _route(task_children, "assign", "task.assign", "Assign queued work without delivery")
    assigning.add_argument("task_id", metavar="TASK_ID")
    assigning.add_argument("--bot", required=True, metavar="BOT")
    assigning.add_argument("--expected-by", metavar="RFC3339|none", help=_DEADLINE_HELP)
    assigning.add_argument("--checkin", metavar="ID")
    assigning.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    withdrawing = _route(task_children, "withdraw", "task.withdraw", "Cancel open fleet work")
    withdrawing.add_argument("task_id", metavar="TASK_ID")
    withdrawing.add_argument("--reason", required=True, metavar="TEXT")
    withdrawing.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    moving = _route(task_children, "move", "task.move",
                    "Move open fleet work into another open workstream")
    moving.add_argument("task_id", metavar="TASK_ID")
    moving.add_argument("--workstream", required=True, metavar="ID",
                        help="The open workstream of the task's fleet and project that it joins")
    moving.add_argument("--reason", required=True, metavar="TEXT")
    moving.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    escalating = _route(task_children, "escalate", "task.escalate",
                        "Ask for human guidance on open fleet work")
    escalating.add_argument("task_id", metavar="TASK_ID")
    escalating.add_argument("--question", required=True, metavar="TEXT")
    escalating.add_argument("--choice", action="append", nargs="+", metavar=("NAME", "LINE"),
                            help="One way to answer: its name (what a button says), then at most one line about it. "
                                 "Give it two to four times. The person can always answer in their own words")
    escalating.add_argument("--recommended", type=int, metavar="N",
                            help="The number of the choice you would take, counted from 1")
    escalating.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    nudging = _route(task_children, "nudge", "task.nudge",
                     "Record a nudge and ask the current fleet manager to act")
    nudging.add_argument("task_id", metavar="TASK_ID")
    nudging.add_argument("--reason", required=True, metavar="TEXT")
    nudging.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    feedback = _route(task_children, "feedback", "task.feedback",
                      "Comment on a task, also one that has ended, as a person at this computer; the team's lead is told",
                      description=_FEEDBACK_HELP, func=_id_and_words)
    feedback.add_argument("task_id", metavar="TASK_ID")
    feedback.add_argument("--actor", metavar="human:ACTOR",
                          help="Who writes: a person who is on record here")
    feedback.add_argument("--expected-assignment", metavar="ASG_ID|none",
                          help="The task's assignment as you saw it, or none while no bot has the task or once it has "
                               "ended. The comment is refused when that has changed")
    feedback.add_argument("--text", required=True, metavar="TEXT")

    rechecking = _route(task_children, "recheck", "task.recheck",
                        "Ask the current fleet manager about overdue open work")
    from ..task_defaults import DEFAULT_MAX_AGE_H, DEFAULT_REPEAT_H
    rechecking.add_argument("--max-age-h", type=float, default=DEFAULT_MAX_AGE_H)
    rechecking.add_argument("--repeat-h", type=float, default=DEFAULT_REPEAT_H)
    rechecking.add_argument("--dry-run", action="store_true")
    rechecking.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    reviewing = _route(task_children, "review", "task.review", "Deliver your verdict on a GitHub pull request, as a bot",
                       description=_REVIEW_HELP)
    reviewing.add_argument("repo", metavar="OWNER/REPO")
    reviewing.add_argument("--pr", required=True, type=int, metavar="N")
    reviewing.add_argument("--commit", required=True, metavar="FULL_SHA",
                           help="The commit you reviewed. It must be the pull request's newest")
    verdict = reviewing.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--approve", action="store_true")
    verdict.add_argument("--request-changes", action="store_true")
    reviewing.add_argument("--body-file", required=True, metavar="FILE",
                           help="Your findings, as UTF-8 text without a verdict line: the command writes that line")
    reviewing.add_argument("--assignment", metavar="ASG_ID",
                           help="The assignment this review is for. Its task stays open, and an approval card and the "
                                "finished tasks find the verdict there. Without it the report goes to the fleet manager "
                                "on no task")
    reviewing.add_argument("--ends-task", action="store_true",
                           help="Also complete that assignment, which ends its whole task, as assignment complete does")

    reassigning = _route(task_children, "reassign", "task.reassign",
                         "Close the current assignment and route its successor")
    reassigning.add_argument("task_id", metavar="TASK_ID")
    reassigning.add_argument("--bot", required=True, metavar="BOT")
    reassigning.add_argument("--reason", required=True, metavar="TEXT")
    reassigning.add_argument("--expected-by", metavar="RFC3339|none", help=_DEADLINE_HELP)
    reassigning.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    accepting = _route(assignment_children, "accept", "assignment.accept",
                       "Acknowledge the caller's exact current assignment")
    accepting.add_argument("assignment_id", metavar="ASSIGNMENT_ID")

    delivering = _route(assignment_children, "deliver", "assignment.deliver",
                        "Deliver a recorded assignment to its current worker", func=_deliver)
    delivering.add_argument("assignment_id", metavar="ASSIGNMENT_ID")
    content = delivering.add_mutually_exclusive_group(required=True)
    content.add_argument("--text", metavar="TEXT", help="Assignment instructions as one argument")
    content.add_argument("--file", metavar="FILE", help="Read assignment instructions from a UTF-8 file")
    content.add_argument("--show-notes", action="store_true",
                         help="Only show the lines that --notes would add: nothing is recorded or sent, and no request "
                              "ID is needed")
    delivering.add_argument(
        "--notes", metavar="WORDS",
        help="Search the vault set for your bot for these words (two to four), and put the title and date of at most "
             "three notes under your instructions. No text of a note goes along. A search that finds nothing, fails or "
             "takes more than ten seconds never stops the delivery, and the answer says which")
    delivering.add_argument("--retry-uncertain", action="store_true")
    from ..task_defaults import WHEN_IDLE_MINUTES, WHEN_IDLE_MOST_MINUTES
    delivering.add_argument(
        "--when-idle", nargs="?", type=int, const=WHEN_IDLE_MINUTES, metavar="MINUTES",
        help="Let the instructions wait until the worker is free and its input box is empty, at most this many minutes "
             f"(without a number {WHEN_IDLE_MINUTES}, at most {WHEN_IDLE_MOST_MINUTES}) and never past the assignment's "
             "deadline. The command returns at once. They go in once, behind older messages that wait for the same bot. The "
             "wait ends when the assignment ends or newer instructions for it are on record, also when the newer ones then "
             "don't go in. If those that wait do not go in, the framework tries for a day to give you a message that says "
             "why; it sends none when newer ones took their place.")

    rescheduling = _route(assignment_children, "reschedule", "assignment.reschedule",
                          "Move an open assignment's deadline, recorded on the same assignment")
    rescheduling.add_argument("assignment_id", metavar="ASSIGNMENT_ID")
    rescheduling.add_argument("--expected-by", required=True, metavar="RFC3339|none",
                              help="The new RFC3339 deadline, or 'none' for open-ended")
    rescheduling.add_argument("--reason", required=True, metavar="TEXT")
    rescheduling.add_argument("--by", metavar="ACTOR", help="Provenance, never caller authority")

    for verb in ("progress", "block", "return", "complete", "fail"):
        help_text = ("Complete the whole task and notify the fleet manager" if verb == "complete"
                     else "Record a linked report, then notify the fleet manager")
        description = (_PROGRESS_HELP if verb == "progress" else
                       "Closes the whole task, not only this assignment. If implementation or review "
                       "is an intermediate step, report assignment progress and let the manager "
                       "reassign the same open task. Complete only after the reviewed outcome is verified."
                       if verb == "complete" else None)
        reporting = _route(assignment_children, verb, "assignment." + verb,
                           help_text, description=description)
        reporting.add_argument("assignment_id", metavar="ASSIGNMENT_ID")
        reporting.add_argument("--summary" if verb in ("progress", "complete") else "--reason",
                               required=True, metavar="TEXT")
        reporting.add_argument("--retry-uncertain", action="store_true")
        add_report_flags(reporting)
