"""Dependency-light registration for canonical task and assignment reads."""

from . import lazy, since_value

_dispatch = lazy(".task_read")
_review_dispatch = lazy(".task_reviews")


def _route(children, verb, command, help, description=None):
    parser = children.add_parser(verb, help=help, description=description)
    parser.add_argument("--json", action="store_true", help="One schema-1 result object")
    parser.set_defaults(func=_dispatch, public_command=command)
    return parser


def register_recap_parser(fleet_children):
    recap = _route(fleet_children, "recap", "fleet.recap", "What the team finished, what is blocked and what is open",
                   description="What the team's record says ended since a moment, newest first, and which tasks are "
                               "blocked or open now, oldest first: at most 20 a section, with the totals. Only work "
                               "recorded as a task is here, and a pull request link is what a report named, not what "
                               "GitHub has done with it since.")
    since_value(recap)
    recap.add_argument("--since", metavar="TIME", default="7d",
                       help="Endings from this time on: a time with its zone (2026-12-23T00:00:00+01:00), or a number "
                            "of minutes, hours or days back from now (30m, 24h, 7d; default 7d)")


def register_task_read_subparsers(sub, task_children):
    listing = _route(task_children, "list", "task.list", "List canonical tasks in the active fleet",
                     description="List canonical tasks in the active fleet: each task's state and "
                                 "assignments, and each recorded event of the page once (data.events). "
                                 "With --match, the tasks that hold the words, newest task first: see there. "
                                 "With --since, the tasks that ended since that moment, newest first, "
                                 "each with the words it was ended with. With --as-of, the tasks as they stood then. "
                                 "Without --json each task is one line, tab-separated: ID, state, who holds it, "
                                 "since when, its deadline (late once it has passed) and title; --since has lines "
                                 "of its own. Who holds it reads nobody where an open task waits for somebody, "
                                 "unknown where the task is unresolved and a dash where it is finished. "
                                 "With --merged, the open tasks whose pull requests are merged: see there.")
    listing.add_argument("--state", choices=(
        "open", "queued", "assigned", "active", "blocked", "completed", "failed", "cancelled", "all"),
                         help="Which tasks: open by default, every state with --match")
    listing.add_argument("--match", metavar="WORDS",
                         help="Only the tasks that hold every one of these words in their title, request, reports, "
                              "questions or reasons, newest task first. The words may stand in any order and in "
                              "different texts, large and small letters count the same, a word is found inside a "
                              "longer one too, and no character stands for another one. Each task says where the "
                              "words are; task show ID --json holds the texts. Answers to questions, comments, "
                              "delivered instructions, and the reasons of a move or a permission, are not searched, "
                              "and a text that the record does not keep can't be found. Works with --state, --bot, "
                              "--as-of and --cursor, not with --since or --merged")
    listing.add_argument("--bot", metavar="BOT", help="Only assignments for this active bot")
    since_value(listing)
    listing.add_argument("--since", metavar="TIME",
                         help="With --state completed, failed or cancelled: ended at or after this time, "
                              "which needs its zone (2026-12-23T00:00:00+01:00), or a number of minutes, hours or "
                              "days back from now (30m, 24h, 7d)")
    listing.add_argument("--as-of", metavar="TIME",
                         help="The tasks as they stood at TIME, which needs its zone and has passed: --state and "
                              "--bot read that moment. It comes from this computer's record and its writers' clocks, "
                              "from the record's start on, so work open before that start may be missing. It does not "
                              "say how far instructions got. --bot takes a bot the team has today")
    listing.add_argument("--merged", action="store_true",
                         help="Only the open tasks of this page whose pull requests are merged: at least one of a "
                              "task's is merged, none is still open and none is unknown to GitHub. Asks GitHub, as "
                              "task show does, and changes nothing. Each line ends with the task's pull requests. A "
                              "task that GitHub gives no full answer about follows on a line that begins with not "
                              "known. The last lines say how many tasks were looked at and whether the list goes on")
    listing.add_argument("--limit", type=int, metavar="N",
                         help="Page size, 1 to 1000 (default 100); with --since or --match 1 to 50 (default 50)")
    listing.add_argument("--cursor", metavar="TOKEN", help="Continue the same scope and filters")
    showing = _route(task_children, "show", "task.show", "Show one canonical task ID",
                     description="Show one canonical task ID: its state, each of its assignments and "
                                 "each recorded event once (data.events). Without --json: the state and title, "
                                 "who holds the task or how it ended, the last report on it and its pull requests.")
    showing.add_argument("task_id", metavar="TASK_ID",
                         help="A task ID, or wi_ and at least 8 of its hex digits")

    reviews = task_children.add_parser("reviews", help="Read current PR verdicts and host-wide review attribution")
    reviews.add_argument("repo", metavar="OWNER/REPO")
    reviews.add_argument("--pr", type=int, metavar="N", help="Inspect one PR; default is open PRs")
    reviews.add_argument("--limit", type=int, default=50, metavar="N", help="Maximum open PRs, 1 to 1000")
    reviews.add_argument("--json", action="store_true", help="One schema-1 result object")
    reviews.set_defaults(func=_review_dispatch, public_command="task.reviews")

    assignment = sub.add_parser("assignment", help="Read canonical assignment records")
    children = assignment.add_subparsers(dest="assignment_command", required=True)
    showing = _route(children, "show", "assignment.show", "Show one canonical assignment ID",
                     description="Show one canonical assignment ID: its state, its task, each recorded "
                                 "event once (data.events) and the recorded delivery. The deadline watch "
                                 "(not_due, overdue, orphaned, past_due) is not part of this record; "
                                 "claudlobby brief reports it.")
    showing.add_argument("assignment_id", metavar="ASSIGNMENT_ID",
                         help="An assignment ID, or asg_ and at least 8 of its hex digits")
    return children
