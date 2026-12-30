"""Small public setup route registrations for the existing host/fleet groups."""

from importlib import import_module

from ..command_result import execute, missing

#: The ready-made teams that work on one new git project: ``--project-new`` names it.
PROJECT_TEAMS = ("project-team", "product-engineering", "data-platform", "platform-upkeep",
                 "online-store")
#: The ready-made teams that work without a project, on what their owner gives them.
TEAMS_WITHOUT_PROJECT = ("chief-of-staff",)
#: Every ready-made team, with or without a project.
READY_MADE_TEAMS = PROJECT_TEAMS + TEAMS_WITHOUT_PROJECT
TEMPLATES = ("revenue-web-app", "local-project", *READY_MADE_TEAMS)
#: What `bot add` says without its file: the three lines that make a bot, and where the jobs stand.
BOT_FILE = ("Write the bot in a file, one line each, and name it with --config: `name: designer`, "
            "`expertise: [software-engineering]`, `mission: Draw each page before it is built.` "
            "The jobs: claudlobby library list")


def _dispatch(args):
    args.activation_id = None
    return execute(args.public_command,
                   lambda: import_module(".setup", __package__).dispatch(args),
                   json_output=args.json, request_id=None)


def register_host_setup(hosts):
    parser = hosts.add_parser("setup", help="Prepare a managed Git installation on a cold host")
    for flag in ("installation", "interpreter"):
        parser.add_argument(f"--{flag}", required=True, metavar="PATH")
    parser.add_argument("--remote", required=True, metavar="REMOTE", help="Explicit trusted Git remote")
    parser.add_argument("--ref", required=True, metavar="REF", help="Resolve this ref once for preparation")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=_dispatch, public_command="host.setup")


def register_fleet_setup(children):
    parser = children.add_parser("setup", help="Prepare the first authored fleet through the managed Git updater")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", metavar="FILE")
    source.add_argument("--template", choices=TEMPLATES,
                        help="Use the candidate team shipped in the managed source")
    parser.add_argument("--repository", metavar="OWNER/REPO", help="Explicit approved repository for --template")
    parser.add_argument("--project-directory", metavar="PATH", help="Locally approved existing directory for local-project")
    parser.add_argument("--project-new", metavar="NAME",
                        help="Name of the new git project the team starts on this computer")
    parser.add_argument("--goal", metavar="TEXT", help="Explicit approved goal for --template")
    parser.add_argument("--plan-only", action="store_true",
                        help="Prepare the same update operation without native updater enrollment or dispatch")
    parser.add_argument("--install-directory", required=True, metavar="PATH", help="Exact native install directory, including with --plan-only")
    parser.add_argument("--replace-config", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.set_defaults(func=_dispatch, public_command="fleet.setup")


def _dispatch_add(args):
    args.activation_id = None
    name = args.public_command.replace(".", "_")
    return execute(args.public_command,
                   lambda: getattr(import_module(f".{name}", __package__), name)(args),
                   json_output=args.json, request_id=None)


def register_fleet_add(children):
    _register_add(children, "fleet.add", help="Add a team to this computer: show the plan, then start it",
                  config="The new team's fleet.yaml, kept outside local/")


def register_bot_add(children):
    parser = _register_add(children, "bot.add",
                           help="Add a bot to the selected --fleet: show the plan, then start it",
                           config="The new bot as YAML: its name, and the settings it would have in fleet.yaml")
    parser.hints = {missing(["--config"]): BOT_FILE}


def _register_add(children, command, *, help, config):
    parser = children.add_parser("add", help=help)
    parser.add_argument("--config", required=True, metavar="FILE", help=config)
    parser.add_argument("--start", metavar="REVIEW", help="Start the plan this review came from")
    parser.add_argument("--json", action="store_true", help="One schema-1 result object")
    parser.set_defaults(func=_dispatch_add, public_command=command)
    return parser
