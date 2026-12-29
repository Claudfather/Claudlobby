"""Dependency-light registration for canonical fleet event reads."""

from . import lazy

_dispatch = lazy(".events")


def register_event_read_subparsers(sub):
    event = sub.add_parser("event", help="Read fleet events recorded on the Plane")
    children = event.add_subparsers(dest="event_action", required=True)
    listing = children.add_parser("list", help="List recent events in the selected fleet")
    listing.add_argument("--bot", help="Events recorded for this bot, and those that list it by name, marked"
                         " (names BOT); a name that stands only in an event's text is not found")
    listing.add_argument("--host", action="store_true",
                         help="The events recorded for this computer, with their text; for the operator's shell only")
    listing.add_argument("--all-fleets", action="store_true",
                         help="The events of every fleet on this computer, each with its fleet;"
                              " for the operator's shell only")
    listing.add_argument("--type", help="Filter by event type")
    listing.add_argument("--source", help="Filter by emitting script")
    listing.add_argument("--critical", action="store_true", help="Only registry-critical events")
    listing.add_argument("--since", help="Window or instant: 24h, 7d, 30m, or ISO instant")
    listing.add_argument("--limit", type=int, default=50, help="Page size, 1 to 1000")
    listing.add_argument("--cursor", help="Continue the same fleet and filters")
    listing.add_argument("--json", action="store_true", help="One schema-1 result object")
    listing.set_defaults(func=_dispatch, public_command="event.list")
    showing = children.add_parser("show", help="Show one event by its stable Plane event ID")
    showing.add_argument("event_id", metavar="EVENT_ID")
    showing.add_argument("--json", action="store_true", help="One schema-1 result object")
    showing.set_defaults(func=_dispatch, public_command="event.show")
