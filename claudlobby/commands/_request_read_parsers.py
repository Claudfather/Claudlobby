"""Dependency-light registration for retained request inspection."""

from ..reference_hints import PREFIX_MIN_HEX
from . import lazy

_dispatch = lazy(".request_read")


def register_request_read_subparsers(sub):
    request = sub.add_parser("request", help="Inspect retained request outcomes")
    children = request.add_subparsers(dest="request_command", required=True)
    showing = children.add_parser(
        "show", help="Show one retained request and independent recording proof",
        epilog="For remote delivery, look for receipt=received and integrity=delivered. "
               "In JSON, check that data.message.confirmed is true. Check recording_proof "
               "separately for committed evidence. A submitted transport alone cannot prove delivery.",
    )
    showing.add_argument("request_id", metavar="REQUEST_ID",
                         help=f"Full request UUID for remote sends. Local lookups accept {PREFIX_MIN_HEX} or more leading characters.")
    showing.add_argument("--json", action="store_true", help="One schema-1 result object")
    showing.set_defaults(func=_dispatch, public_command="request.show")
    pending = children.add_parser(
        "pending", help="Find unresolved sends from this operator account",
        description="Run locally without a host or fleet selector. Use the listed request show "
                    "command to inspect the original destination. An empty list cannot prove delivery.")
    pending.add_argument("--json", action="store_true")
    pending.add_argument("--dismiss", metavar="REF", help="Confirm local dismissal while delivery stays unknown")
    pending.set_defaults(func=lazy("..pending_requests"), public_command="request.pending")
