"""Dependency-light grammar for the first generated-bot message mutation."""

from ..command_result import SingleSelector
from ..reference_hints import REMOTE_REQUEST_SHOW_EXAMPLE
from . import lazy

_dispatch = lazy(".message_write", request_id=True)
_ack_dispatch = lazy(".report_write", request_id=True)


class _Recipients(SingleSelector):
    """The first name stays where a send to one bot has it. Each further one goes into ``more_to``."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is None or not values.strip():
            super().__call__(parser, namespace, values, option_string)
        else:
            namespace.more_to = [*(getattr(namespace, "more_to", None) or ()), values]


def _add_when_idle(parser):
    from ..task_defaults import WHEN_IDLE_MINUTES, WHEN_IDLE_MOST_MINUTES
    parser.add_argument(
        "--when-idle", nargs="?", type=int, const=WHEN_IDLE_MINUTES, metavar="MINUTES",
        help="Bots only. Let the message wait until the recipient is free and its input box is empty, at most this many "
             f"minutes (without a number {WHEN_IDLE_MINUTES}, at most {WHEN_IDLE_MOST_MINUTES}). The command returns at once. "
             "The message goes in once, behind older ones that wait for the same bot; a message without this option goes in "
             "before it. If it does not go in, the framework tries for a day to give you a message that says why.")


def register_message_write_subparsers(children):
    sending = children.add_parser(
        "send", help="Send one ordinary message to a declared bot, or to several of one team",
        description="For remote sends, select both --host and --fleet before message send.",
        epilog=f"Verify with {REMOTE_REQUEST_SHOW_EXAMPLE}. "
               "Keep the original UUID. If the reply is lost, run claudlobby request pending "
               "on this account and inspect the original request. Do not resend.",
    )
    sending.add_argument("--json", action="store_true", help="One schema-1 result object")
    sending.add_argument("--to", action=_Recipients, required=True, metavar="BOT",
                         help="BOT or FLEET/BOT. For remote sends, the prefix must match --fleet. A bot may give it up "
                              "to 10 times, for bots of one team: each gets a message of its own.")
    content = sending.add_mutually_exclusive_group(required=True)
    content.add_argument("--text", metavar="TEXT")
    content.add_argument("--file", metavar="FILE")
    sending.add_argument("--kind", choices=("question", "notice", "chat"), default="chat")
    sending.add_argument("--request-id", action=SingleSelector, metavar="UUID",
                         help="Stable request UUID. Required unless a direct operator confirms in a terminal.")
    sending.add_argument("--retry-uncertain", action="store_true",
                         help="Generated bots only. Operators inspect the original request instead.")
    _add_when_idle(sending)
    sending.set_defaults(func=_dispatch, public_command="message.send")

    replying = children.add_parser("reply", help="Reply to a recorded message from a declared bot")
    replying.add_argument("--json", action="store_true", help="One schema-1 result object")
    replying.add_argument("message_id", metavar="MESSAGE_ID")
    content = replying.add_mutually_exclusive_group(required=True)
    content.add_argument("--text", metavar="TEXT")
    content.add_argument("--file", metavar="FILE")
    replying.add_argument("--request-id", metavar="UUID",
                          help="Stable request UUID. Without it the command makes one from the message and the text, "
                               "so the same command run again never sends the same answer twice.")
    replying.add_argument("--retry-uncertain", action="store_true")
    _add_when_idle(replying)
    replying.set_defaults(func=_dispatch, public_command="message.reply")

    opening = children.add_parser(
        "open", help="A team lead's one opening message to the person who started its team",
        description="Only the lead of a team started with no goal runs it, and only once: core finds the person, "
                    "who is never named. Recorded in the team's chat and carried by nothing. Text only: one "
                    "paragraph of at most 500 characters; there is no --file.")
    opening.add_argument("--json", action="store_true", help="One schema-1 result object")
    opening.add_argument("--text", required=True, metavar="TEXT")
    opening.add_argument("--wait", type=int, default=0, metavar="SECONDS",
                         help="Wait up to this long (at most 540) for the person to be able to message the team.")
    opening.set_defaults(func=_dispatch, public_command="message.open")


def register_report_write_subparsers(fleet_children):
    from ._report_read_parsers import register_report_read_subparsers
    from ._task_write_parsers import add_report_flags

    reports = fleet_children.add_parser("reports", help="Fleet report operations")
    children = reports.add_subparsers(dest="report_command", required=True)
    register_report_read_subparsers(children)
    acknowledging = children.add_parser("ack", help="Acknowledge the exact report prefix you read")
    acknowledging.add_argument("--json", action="store_true", help="One schema-1 result object")
    acknowledging.add_argument("--through", required=True, metavar="ACK_CURSOR")
    acknowledging.add_argument("--request-id", required=True, metavar="UUID")
    acknowledging.set_defaults(func=_ack_dispatch, public_command="fleet.reports.ack")
    submitting = children.add_parser("submit", help="Send an explicitly unlinked report to your manager")
    submitting.add_argument("--json", action="store_true", help="One schema-1 result object")
    submitting.add_argument("--status", required=True,
                            choices=("progress", "blocked", "completed", "failed"))
    submitting.add_argument("--summary", required=True, metavar="TEXT")
    submitting.add_argument("--request-id", required=True, metavar="UUID")
    submitting.add_argument("--retry-uncertain", action="store_true")
    add_report_flags(submitting)
    submitting.set_defaults(func=_dispatch, public_command="fleet.reports.submit")
