"""Registration for the `connector` family: the keys the fleet's connectors use."""

import argparse

from . import lazy


def register_connector_subparsers(sub):
    connector = sub.add_parser("connector", help="Manage what the selected fleet's bots connect to")
    families = connector.add_subparsers(dest="connector_command", required=True)
    keys = families.add_parser("keys", help="Change the keys the selected fleet's bots use")
    actions = keys.add_subparsers(dest="connector_keys_command", required=True)
    set_ = actions.add_parser(
        "set", help="Ask for one key without showing it, test it, save it for the whole fleet and offer the restarts")
    set_.add_argument("name", metavar="NAME", help="The key's name. Its value is asked for, never given here")
    # Taken so that a value typed after the name is refused with a reason, which argparse would not give.
    set_.add_argument("extra", nargs="*", help=argparse.SUPPRESS)
    set_.add_argument("--json", action="store_true", help="One schema-1 result object")
    set_.set_defaults(func=lazy(".connector_keys"), public_command="connector.keys.set")
