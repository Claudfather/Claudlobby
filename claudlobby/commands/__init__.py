"""Command implementations for the claudlobby CLI."""

from importlib import import_module
import re

from ..command_result import execute

# What argparse reads as a value though it begins with a dash: its own two forms of a negative number, and a
# number with letters such as `-1d`.
_DASH_NUMBER = re.compile(r"^-\d+$|^-\d*\.\d+$|^-\d+[A-Za-z]+$")


def since_value(parser) -> None:
    """Let a `--since -1d` typed with a space reach the command, which refuses it with the forms it takes. argparse
    would otherwise take `-1d` for an option and say that `--since` lacks its value."""
    parser._negative_number_matcher = _DASH_NUMBER


def lazy(module: str, *, request_id: bool = False):
    """The handler that runs `module`'s `dispatch(args)` through `execute`, importing the module
    (named relative to this package) only when its route runs. `request_id=True` puts the
    route's `--request-id` on the result; it is opt-in because `request show` keeps the request
    it reads in a positional `request_id`, which its result must not carry."""
    def dispatch(args):
        identifier = (lambda: getattr(args, "request_id", None)) if request_id else None
        return execute(args.public_command, lambda: import_module(module, __package__).dispatch(args),
                       json_output=args.json, request_id=identifier)

    return dispatch
