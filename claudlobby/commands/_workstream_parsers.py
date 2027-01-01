"""Canonical workstream grammar, loaded without domain imports."""

from . import lazy
from ..command_result import CommandFailure, execute, missing

_dispatch = lazy(".workstream", request_id=True)


def _open(args):
    """A title needs its request ID in the first call. A plan is shown first, and recorded by a yes."""
    absent = [] if args.plan is not None else [
        name for name, value in (("TITLE", args.title), ("--request-id", args.request_id)) if value is None]
    if not absent and (args.plan is not None or args.repo is None and args.as_shown is None):
        return _dispatch(args)

    def refuse():
        raise CommandFailure("invalid_argument", f"invalid argument: {missing(absent)}" if absent
                             else "--repo and --as-shown go with --plan",
                             hint="inspect claudlobby workstream open --help")
    return execute(args.public_command, refuse, json_output=args.json, request_id=args.request_id)


def register_workstream_subparsers(sub):
    parent = sub.add_parser("workstream", help="Read or update selected-fleet workstreams")
    children = parent.add_subparsers(dest="workstream_action", required=True)
    for verb in ("list", "show", "open", "progress", "renew", "block", "unblock", "close", "prune"):
        parser = children.add_parser(verb)
        if verb in ("show", "progress", "renew", "block", "unblock", "close"):
            parser.add_argument("id", metavar="WORKSTREAM_ID")
        if verb == "show":
            parser.description = ("What waits for a person, then each task with who has it and its pull requests. "
                                  "GitHub is asked whether those are merged, for 10 seconds at most.")
            parser.add_argument("--all", action="store_true", help="show every ended task, not only the newest 10")
        if verb == "open":
            parser.description = ("Open a goal by its TITLE, or with --plan a goal and one task for each slice of a "
                                  "plan. The plan is shown first: a yes at a terminal records it, elsewhere the same "
                                  "command with --as-shown and --request-id. Goal and tasks are recorded together or "
                                  "not at all. No task is assigned, delivered or started.")
            parser.add_argument("title", metavar="TITLE", nargs="?")
            parser.add_argument("--plan", metavar="DIR", help="a plan's folder, in the form that /claudna:forge writes "
                                "(clauDNA 0.42.0): one 00_….md, and one 01_….md and so on for each slice; a .md file "
                                "whose name does not begin with a digit is left out and named")
            parser.add_argument("--as-shown", metavar="CODE",
                                help="with --plan: record what the call without it showed")
            parser.add_argument("--repo", metavar="OWNER/REPO", help="with --plan: the repository of its tasks")
            parser.add_argument("--id")
            parser.add_argument("--project")
            parser.add_argument("--owner")
            parser.add_argument("--next")
        if verb == "progress":
            parser.add_argument("--next")
        if verb in ("renew", "block", "unblock"):
            parser.add_argument("--note", required=True)
        if verb == "block":
            parser.add_argument("--on", required=True, metavar="ACTOR")
        if verb == "close":
            parser.add_argument("--status", choices=("done", "abandoned"), default="done")
        if verb not in ("list", "show"):
            parser.add_argument("--request-id", required=verb != "open", metavar="UUID")
            parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=_open if verb == "open" else _dispatch, public_command=f"workstream.{verb}")
