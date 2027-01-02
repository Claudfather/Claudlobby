"""Registration for the `connector` family: the keys the fleet's connectors use."""

import argparse

from ..command_result import SingleSelector
from . import lazy


def register_connector_subparsers(sub):
    connector = sub.add_parser("connector", help="Manage what the selected fleet's bots connect to")
    families = connector.add_subparsers(dest="connector_command", required=True)
    keys = families.add_parser("keys", help="Change, list or test the keys the selected fleet's bots use")
    actions = keys.add_subparsers(dest="connector_keys_command", required=True)
    set_ = actions.add_parser(
        "set", help="Ask for keys without showing them, test them, save them for the whole fleet or one bot and offer the restarts")
    set_.add_argument("names", metavar="NAME", nargs="*", help="A key's name. Its value is asked for, never given here")
    set_.add_argument("--bot", metavar="BOT", action=SingleSelector, help="Save for this bot alone, not for the whole fleet")
    set_.add_argument("--stdin", action="store_true",
                      help="Read the value of one key from standard input, such as from a password manager's command. One line "
                           "break at its end is left out, and a value with any other is refused")
    set_.add_argument("--file", metavar="PATH", action=SingleSelector,
                      help="Read it from a file, by the same rule. For a key that is a file, save a copy of this one")
    set_.add_argument("--window", action="store_true",
                      help="Open a page in the browser of this computer to type one key in, or without a NAME to paste several")
    set_.set_defaults(func=lazy(".connector_keys"), public_command="connector.keys.set", extra=[])
    remove = actions.add_parser(
        "remove", help="Say what the bots get instead of one key, remove it on a yes and offer the restarts")
    remove.add_argument("name", metavar="NAME", help="The key's name")
    remove.add_argument("--bot", metavar="BOT", action=SingleSelector,
                        help="Remove the value that this bot alone has, not the whole fleet's")
    remove.set_defaults(func=lazy(".connector_keys"), public_command="connector.keys.remove")
    # Taken so that a value typed after the name is refused with a reason, which argparse would not give.
    remove.add_argument("extra", nargs="*", help=argparse.SUPPRESS)
    list_ = actions.add_parser(
        "list", help="Say where each key comes from, what its last test answered and which running bots have another one")
    list_.add_argument("--bot", metavar="BOT", action=SingleSelector, help="The keys of this bot alone")
    # For the front end's `connectors` read, which starts this command: the list in the form a screen takes, with `--json`.
    list_.add_argument("--for-screen", action="store_true", help=argparse.SUPPRESS)
    list_.set_defaults(func=lazy(".connector_keys"), public_command="connector.keys.list")
    test = actions.add_parser(
        "test", help="Ask each provider whether the saved keys work, and record the answers")
    test.add_argument("name", metavar="NAME", nargs="?", help="One key's name. Every key is tested without it")
    test.set_defaults(func=lazy(".connector_keys"), public_command="connector.keys.test")
    link = families.add_parser(
        "link", help="Give the team a GitHub App of its own: a page in the browser of this computer goes to GitHub, where you "
                     "confirm it, and its key comes straight here")
    link.add_argument("service", choices=["github"], help="The service: github, for a GitHub App of the team's own")
    link.add_argument("--existing", action="store_true",
                      help="The App is there already. You are asked for its ID and its key file at the terminal, GitHub says the "
                           "rest, and it is saved on a yes")
    link.set_defaults(func=lazy(".connector_link"), public_command="connector.link", bot=None)
    for one in (set_, remove, list_, test, link):
        one.add_argument("--json", action="store_true", help="One schema-1 result object")
