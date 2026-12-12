"""Registration for `project merge`, the project family's one verb that changes anything."""

from importlib import import_module

from ..command_result import execute


def _dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".project_merge", __package__).dispatch(args),
                   json_output=args.json, request_id=getattr(args, "request_id", None))


def register_project_merge(children):
    merge = children.add_parser(
        "merge", help="Ask the owner to approve merging one commit into a project's main, then merge it")
    merge.add_argument("project", metavar="PROJECT", help="Exact name of one of this bot's projects")
    merge.add_argument("--request", action="store_true",
                       help="Record the owner's approval request for this exact commit; merges nothing")
    merge.add_argument("--task", dest="task_id", metavar="TASK_ID", help="With --request: the task being merged")
    merge.add_argument("--reason", metavar="TEXT", help="With --request: why, shown to the owner")
    merge.add_argument("--permission", dest="permission_id", metavar="PERMISSION_ID",
                       help="Without --request: the owner's approval of this exact request")
    merge.add_argument("--branch", required=True, metavar="BRANCH", help="The reviewed task branch")
    merge.add_argument("--commit", required=True, metavar="SHA", help="The reviewed full commit id")
    merge.add_argument("--request-id", required=True, metavar="UUID")
    merge.add_argument("--json", action="store_true", help="One schema-1 result object")
    merge.set_defaults(func=_dispatch, public_command="project.merge")
