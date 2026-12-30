"""Registration for the project family's verbs beyond `list` and `show`."""

from importlib import import_module

from ..command_result import execute


def _dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".project_merge", __package__).dispatch(args),
                   json_output=args.json, request_id=getattr(args, "request_id", None))


def _look(args):
    return execute(args.public_command, lambda: import_module(".project_look", __package__).dispatch(args),
                   json_output=args.json)


def _exchange(args):
    return execute(args.public_command, lambda: import_module(".project_exchange", __package__).dispatch(args),
                   json_output=args.json)


def register_project_exchange(children):
    for verb, text in (
            ("bring-back", "Get the team's result as a new folder beside your own, which isn't changed"),
            ("take-latest", "Give the team the newer files of the folder its project came from")):
        parser = children.add_parser(verb, help=text, description=f"{text}. Without --yes it only shows what would happen.")
        parser.add_argument("project", metavar="PROJECT", help="Name of a project that came from a folder here")
        parser.add_argument("--yes", metavar="REVIEW", help="Do exactly what the review with this code showed")
        parser.add_argument("--json", action="store_true", help="One schema-1 result object")
        parser.set_defaults(func=_exchange, public_command=f"project.{verb}")


def register_project_look(children):
    text = "Look whether a folder on this computer can be given to a team; reads only"
    look = children.add_parser("look", help=text, description=text)
    look.add_argument("folder", metavar="FOLDER", help="A folder inside your home folder")
    look.add_argument("--without-history", action="store_true",
                      help="For a git project: today's files only, so key files in its history stay behind")
    look.add_argument("--bots", type=int, default=1, metavar="N", help="How many bots would get a copy (default 1)")
    look.add_argument("--json", action="store_true", help="One schema-1 result object")
    look.set_defaults(func=_look, public_command="project.look")


def register_project_merge(children):
    merge = children.add_parser(
        "merge", help="Ask the owner to approve merging one commit into a project's main, then merge it; "
                      "or merge one that another bot has checked, where the owner lets the team")
    merge.add_argument("project", metavar="PROJECT", help="Exact name of one of this bot's projects")
    merge.add_argument("--request", action="store_true",
                       help="Record the owner's approval request for this exact commit; merges nothing")
    merge.add_argument("--checked", action="store_true",
                       help="Merge without asking, if the owner lets the team and another bot found this exact commit good")
    merge.add_argument("--task", dest="task_id", metavar="TASK_ID",
                       help="With --request or --checked: the task being merged")
    merge.add_argument("--reason", metavar="TEXT", help="With --request: why, shown to the owner")
    merge.add_argument("--permission", dest="permission_id", metavar="PERMISSION_ID",
                       help="Without --request or --checked: the owner's approval of this exact request")
    merge.add_argument("--branch", required=True, metavar="BRANCH", help="The reviewed task branch")
    merge.add_argument("--commit", required=True, metavar="SHA", help="The reviewed full commit id")
    merge.add_argument("--request-id", required=True, metavar="UUID")
    merge.add_argument("--json", action="store_true", help="One schema-1 result object")
    merge.set_defaults(func=_dispatch, public_command="project.merge")
