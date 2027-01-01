"""Dependency-light registration for read-only context and equipment views."""

from argparse import SUPPRESS
from importlib import import_module

from . import lazy
from ..command_result import execute


_STOP_NOW = "Stop at once, even in the middle of a step"


def _dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".orientation", __package__).dispatch(args),
                   json_output=args.json)


def _inbox_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".inbox_read", __package__).dispatch(args),
                   json_output=args.json)


def _usage_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".usage_read", __package__).dispatch(args),
                   json_output=args.json)


def _compactions_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".compactions_record", __package__).dispatch(args),
                   json_output=args.json)


def _status_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".status_read", __package__).dispatch(args),
                   json_output=args.json)


def _runtime_read_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".runtime_read", __package__).dispatch(args),
                   json_output=args.json)


def _automation_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".automation", __package__).dispatch(args),
                   json_output=args.json, request_id=getattr(args, "request_id", None))


def _bot_runtime_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".bot_runtime", __package__).dispatch(args),
                   json_output=args.json)


def _fleet_notify_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".fleet_notify", __package__).dispatch(args),
                   json_output=args.json)


def _fleet_pause_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".fleet_pause", __package__).dispatch(args),
                   json_output=args.json)


def _leave_alone_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".leave_alone", __package__).dispatch(args),
                   json_output=args.json)


def _bot_create_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".scaffolding", __package__).cmd_new_bot(args),
                   json_output=args.json)


def _fleet_runtime_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".fleet_runtime", __package__).dispatch(args),
                   json_output=args.json)


def _move_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".move_bot", __package__).dispatch(args),
                   json_output=args.json)


def _remove_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".bot_remove", __package__).dispatch(args),
                   json_output=args.json)


def _fleet_move_dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".fleet_move", __package__).dispatch(args),
                   json_output=args.json)


def register_orientation_subparsers(sub, *, list_only=None):
    for domain, description, verbs in (
        ("context", "Read context declarations and available evidence", ("show",)),
        ("bot", "List live sessions and manage individual bots",
         ("show", "capabilities", "start", "stop", "restart", "handoff", "interrupt", "compact")),
        ("fleet", "List deployed fleets and inspect their work", ("show",)),
        ("project", "Read project declarations and available evidence", ("list", "show")),
    ):
        if list_only and domain != list_only:
            continue
        group = sub.add_parser(domain, help=description)
        children = group.add_subparsers(dest=f"{domain}_command", required=True)
        if domain in {"fleet", "bot"}:
            help_text = ("List fleets published on this host" if domain == "fleet" else
                         "List published bots and current sessions. For authored bots use config bots.")
            listing = children.add_parser("list", help=help_text, description=help_text)
            listing.add_argument("--json", action="store_true")
            if domain == "bot":
                listing.add_argument("--running", action="store_true", help="Show ready sessions only")
            listing.set_defaults(func=lazy(".directory_read"), public_command=f"{domain}.list", running=False)
            if list_only:
                return
        if domain == "fleet":
            notify = children.add_parser("notify", help="Notify this fleet through configured alert channels")
            notify.add_argument("--level", required=True, choices=("alert", "notice"))
            notify.add_argument("--event", required=True, metavar="EVENT")
            notify.add_argument("--message", required=True, metavar="TEXT")
            notify.add_argument("--json", action="store_true")
            notify.set_defaults(func=_fleet_notify_dispatch, public_command="fleet.notify")
            pause = children.add_parser(
                "pause", help="Hold this fleet's check-in beat until `fleet resume`; no bot is stopped",
                description="Pause this fleet: the check-in beat starts no new work until `fleet resume`, "
                            "also after a restart or an update. No bot is stopped: running work goes on, "
                            "and alerts, the overdue digest and messages still come. Only a worker's "
                            "report that could not be typed into the manager's box waits in `brief` until "
                            "then. Other timers keep running: the health check, scheduled briefings, and "
                            "the audit sweep where it is on.")
            pause.add_argument("--reason", required=True, metavar="TEXT", help="Why, in one line")
            pause.add_argument("--json", action="store_true", help="One schema-1 result object")
            pause.set_defaults(func=_fleet_pause_dispatch, public_command="fleet.pause")
            resume = children.add_parser("resume", help="End this fleet's pause",
                                         description="End this fleet's pause: the check-in beat starts "
                                                     "work again. The fleet's manager can end its own "
                                                     "pause, but not one that a person set.")
            resume.add_argument("--json", action="store_true", help="One schema-1 result object")
            resume.set_defaults(func=_fleet_pause_dispatch, public_command="fleet.resume")
            logs = children.add_parser("logs", help="Read bounded selected-fleet bot log tails")
            logs.add_argument("--lines", type=int, default=20, metavar="N",
                              help="Lines per file (1–200; default 20)")
            logs.add_argument("--json", action="store_true", help="One schema-1 result object")
            logs.set_defaults(func=_runtime_read_dispatch, public_command="fleet.logs")
            utilization = children.add_parser(
                "utilization", help="Read who got this fleet's work and how busy each bot was",
                description="Who got this fleet's work, and how busy each bot was: the last 7 days here, "
                            "the last 24 hours too with --json. GOT counts every time somebody else gave "
                            "the bot a task; handed on to the bot that already has it, a task counts once. "
                            "NO OPEN WORK is the time the bot had no open task. FINISHED goes to the last "
                            "bot that had the task before the manager closed it: when an engineer's task "
                            "goes on to a reviewer and the manager then closes it, the reviewer finished it "
                            "and the engineer passed it on. Both go by when the bot's part ended, so work "
                            "from before the 7 days is in them too and they need not add up to GOT. A task "
                            "given back, failed or taken back (cancelled, expired, or taken over and not "
                            "finished) is in --json. OPEN is what the bot has now. MEDIAN runs from the "
                            "assignment to its end, with the wait before the bot accepted it. It is not "
                            "working time: a bot can have several tasks at once. BUSY OF SEEN is the busy "
                            "share of the hours in which the bot was observed; work that came without a "
                            "task shows only there. The manager hands the work out, so the line about who "
                            "got nothing leaves the manager out. What the record can't answer reads "
                            "unknown, never 0.")
            utilization.add_argument("--json", action="store_true", help="One schema-1 result object")
            utilization.set_defaults(func=_status_dispatch, public_command="fleet.utilization")
            status = children.add_parser("status", help="Read fleet session, native and recorded status")
            status.add_argument("--json", action="store_true", help="One schema-1 result object")
            status.set_defaults(func=_status_dispatch, public_command="fleet.status")
            uptime = children.add_parser("uptime", help="Read Plane keepalive uptime with coverage")
            uptime.add_argument("--bot", metavar="BOT", help="Exact declared bot ID")
            uptime.add_argument("--window", choices=("24h", "7d", "30d"),
                                help="Window (default: all in JSON, 24h in text)")
            uptime.add_argument("--json", action="store_true", help="One schema-1 result object")
            uptime.set_defaults(func=_status_dispatch, public_command="fleet.uptime")
            compactions = children.add_parser(
                "compactions", help="Record each bot's Claude Code compactions on the Plane")
            compaction_verbs = compactions.add_subparsers(dest="compactions_command", required=True)
            record = compaction_verbs.add_parser(
                "record", help="Record each compact_boundary row appended since the last pass, once,"
                " and the first call after each boundary, once")
            record.add_argument("--json", action="store_true", help="One schema-1 result object")
            record.add_argument(
                "--dry-run", action="store_true",
                help="Print what a pass would record now, the boundaries it would leave waiting"
                     " and the cursor; record nothing and leave the cursor as it is")
            record.set_defaults(func=_compactions_dispatch,
                                public_command="fleet.compactions.record")
            from ._setup_parsers import register_fleet_add, register_fleet_setup
            register_fleet_setup(children)
            register_fleet_add(children)
            move = children.add_parser("move", help="Move an unselected cold fleet into a system container")
            move.add_argument("--system", required=True, metavar="SYSTEM",
                              help="Destination local/SYSTEM/FLEET container")
            move.add_argument("--json", action="store_true", help="One schema-1 result object")
            move.set_defaults(func=_fleet_move_dispatch, public_command="fleet.move")
            for action in ("start", "stop", "restart", "reconcile", "reload", "pulse"):
                route = children.add_parser(action, help=f"{action.capitalize()} selected fleet supervision")
                route.add_argument("--json", action="store_true")
                if action in {"start", "stop", "restart"}:
                    route.add_argument("--workers", action="store_true",
                                       help="Operate workers serially, leaving the manager running")
                if action == "stop":
                    how = route.add_mutually_exclusive_group()
                    how.add_argument("--now", action="store_true",
                                     help=_STOP_NOW + "; without it each bot finishes its step first, the lead last")
                    how.add_argument("--cancel", action="store_true",
                                     help="Take back every stop in the team that is still waiting; starts nothing")
                route.set_defaults(func=_fleet_runtime_dispatch, public_command=f"fleet.{action}")
            from ._message_write_parsers import register_report_write_subparsers
            register_report_write_subparsers(children)
            from ._task_read_parsers import register_recap_parser
            register_recap_parser(children)
            inbox = children.add_parser("inbox", help="Read fleet work and a viewer's report attention")
            inbox.add_argument("--json", action="store_true", help="One schema-1 result object")
            inbox.add_argument("--bot", metavar="VIEWER", help="Read as this declared viewer; never changes caller identity")
            inbox.add_argument("--limit", type=int, default=100, metavar="N",
                               help="Maximum items per work/report section (1–1000)")
            inbox.add_argument("--cursor", metavar="TOKEN", help="Continue the same viewer's work/report pages")
            inbox.set_defaults(func=_inbox_dispatch, public_command="fleet.inbox")
        if domain == "project":
            from ._project_parsers import register_project_exchange, register_project_look, register_project_merge
            register_project_exchange(children)
            register_project_look(children)
            register_project_merge(children)
        if domain in ("bot", "fleet"):
            usage = children.add_parser("usage", help="Read bounded Claude transcript token counts")
            if domain == "bot":
                usage.add_argument("bot_id", metavar="BOT", help="Exact selected-fleet bot ID")
                usage.add_argument("--calls", type=int, nargs="?", const=20, metavar="N",
                                   help="Also list the newest N main-chain calls (20 when N is "
                                        "left out, at most 100) of the bot's newest own session "
                                        "in the window: each call's context, its growth over the "
                                        "previous call, and the 5 largest groups of rows stored "
                                        "before it by kind, target and characters. It reads at "
                                        "most 16 MiB back from the session's end, and the result "
                                        "says when a limit cut it")
            usage.add_argument("--since", default="24h", metavar="DURATION",
                               help="Positive window up to 7d; default 24h")
            usage.add_argument("--json", action="store_true", help="One schema-1 result object")
            usage.set_defaults(func=_usage_dispatch, public_command=f"{domain}.usage")
        if domain == "bot":
            from ._bot_create_parsers import register_bot_create
            register_bot_create(children, _bot_create_dispatch)
            from ._setup_parsers import register_bot_add
            register_bot_add(children)
            remove = children.add_parser("remove", help="Unavailable until common Git roster removal is supported")
            remove.add_argument("bot_id", metavar="BOT", help="Exact retired bot ID")
            remove.add_argument("--purge", action="store_true", help="Reserved; no retained directory is currently deleted")
            remove.add_argument("--json", action="store_true", help="One schema-1 result object")
            remove.set_defaults(func=_remove_dispatch, public_command="bot.remove")
            session = children.add_parser("session", help="Observe one selected private bot session")
            session.add_argument("bot_id", metavar="BOT", help="Exact declared bot ID")
            session.add_argument("--json", action="store_true", help="One schema-1 result object")
            session.set_defaults(func=_runtime_read_dispatch, public_command="bot.session")
            logs = children.add_parser("logs", help="Read bounded log tails for one declared bot")
            logs.add_argument("bot_id", metavar="BOT", help="Exact declared bot ID")
            logs.add_argument("--lines", type=int, default=50, metavar="N",
                              help="Lines per file (1–200; default 50)")
            logs.add_argument("--json", action="store_true", help="One schema-1 result object")
            logs.set_defaults(func=_runtime_read_dispatch, public_command="bot.logs")
            status = children.add_parser("status", help="Read one bot's session, native and recorded status")
            status.add_argument("bot_id", metavar="BOT", help="Exact declared bot ID")
            status.add_argument("--json", action="store_true", help="One schema-1 result object")
            status.set_defaults(func=_status_dispatch, public_command="bot.status")
            move = children.add_parser("move", help="Unavailable until common Git roster movement is supported")
            move.add_argument("bot", metavar="BOT")
            move.add_argument("--to", required=True, metavar="FLEET")
            move.add_argument("--from", dest="from_fleet", metavar="FLEET")
            move.add_argument("--apply", action="store_true", help="Reserved; Git roster movement is not yet supported")
            move.add_argument("--cleanup-source", action="store_true",
                              help="Reserved; no source cleanup is currently performed")
            move.add_argument("--force", action="store_true", help="Reserved; active sessions cannot be moved")
            move.add_argument("--json", action="store_true")
            move.set_defaults(func=_move_dispatch, public_command="bot.move")
            alone = children.add_parser("leave-alone", help="Ask that nothing restarts or stops a bot for some hours, "
                                                            "so that somebody can look at it")
            alone.add_argument("bot_id", metavar="BOT", help="Exact local bot ID")
            alone.add_argument("--reason", metavar="TEXT",
                               help="Why, in one line; whoever tries to restart the bot reads it")
            alone.add_argument("--for", dest="time", metavar="DURATION",
                               help="How long: 30m, 4h or 3d; 4h when not given, 72h at most")
            alone.add_argument("--end", action="store_true", help="Take the note away now")
            alone.add_argument("--json", action="store_true", help="One schema-1 result object")
            alone.set_defaults(func=_leave_alone_dispatch, public_command="bot.leave-alone")
            automation = children.add_parser("automation", help="Read or control one bot's runner state")
            actions = automation.add_subparsers(dest="automation_action", required=True)
            for action in ("status", "pause", "resume", "record"):
                route = actions.add_parser(action)
                route.add_argument("bot_id", metavar="BOT", help="Exact selected-fleet bot ID")
                if action == "pause":
                    route.add_argument("--reason", required=True, metavar="TEXT")
                if action == "record":
                    route.add_argument("--outcome", required=True,
                                       choices=("completed", "bypassed", "needs-input", "blocked", "partial"))
                    route.add_argument("--pr", metavar="URL")
                    route.add_argument("--issue", metavar="URL")
                if action != "status":
                    route.add_argument("--request-id", required=True, metavar="UUID")
                route.add_argument("--json", action="store_true")
                route.set_defaults(func=_automation_dispatch,
                                   public_command=f"bot.automation.{action}")
        for verb in verbs:
            route = children.add_parser(verb, help=f"{verb.capitalize()} {domain} context")
            route.add_argument("--json", action="store_true", help="One schema-1 result object")
            route.set_defaults(func=_bot_runtime_dispatch if domain == "bot" and verb in {"start", "stop", "restart", "handoff", "interrupt", "compact"}
                               else _dispatch, public_command=f"{domain}.{verb}")
            if domain == "bot":
                route.add_argument("bot_id", metavar="BOT", help="Exact local bot ID")
                if verb == "show":
                    route.add_argument("--parts", action="store_true",
                                       help="List every part of the composed CLAUDE.md by size")
                elif verb == "restart":
                    route.add_argument("--ceiling", type=int, metavar="SECONDS",
                                       help="Override the per-bot bridge readiness ceiling")
                    route.add_argument("--fresh", action="store_true",
                                       help="Start a new session that resumes from the saved "
                                            "handoff, instead of continuing the current one")
                elif verb == "start":
                    mode = route.add_mutually_exclusive_group()
                    mode.add_argument("--adopt", action="store_true",
                                      help="Checkpoint a ready session with no installed service, stop its "
                                           "private server and resume that session under supervision")
                    mode.add_argument("--fresh", action="store_true",
                                       help="Start a new session that resumes from the saved "
                                            "handoff, instead of continuing the retained one. A "
                                            "session that is not ready is stopped and replaced "
                                            "without saving a new handoff; a ready session is "
                                            "refused: bot restart --fresh saves one first")
                elif verb == "stop":
                    route.add_argument("--reason", metavar="TEXT",
                                       help="Why it is stopped, recorded with the stop (#2243)")
                    how = route.add_mutually_exclusive_group()
                    how.add_argument("--now", action="store_true",
                                     help=_STOP_NOW + "; without it the bot finishes its step first")
                    how.add_argument("--cancel", action="store_true",
                                     help="Take back a stop that is still waiting for the step to end")
                    # The every-minute job's (keepalive-all.sh): carry out the stop on record.
                    how.add_argument("--carry-out", action="store_true", help=SUPPRESS)
                elif verb == "handoff":
                    route.add_argument("--check", action="store_true",
                                       help="Send nothing; read whether the last requested handoff "
                                            "was saved, is pending or is unknown (#990)")
                elif verb == "compact":
                    route.add_argument("--request-id", metavar="UUID",
                                       help="On your own ID: this request's UUID. A bot's compact "
                                            "on itself records a request and types nothing (#1053)")
                    how = route.add_mutually_exclusive_group()
                    how.add_argument("--carry-on", action="store_true",
                                     help="On your own ID: once the compaction is done, one line tells you to "
                                          "carry on with your open work. Without it you stay idle until "
                                          "somebody writes to you. A pending request, such as your "
                                          "close's, gets the line too (#3779)")
                    how.add_argument("--cancel", action="store_true",
                                     help="On your own ID: withdraw your pending compaction request")
            elif domain == "project" and verb == "show":
                route.add_argument("project_id", metavar="PROJECT", help="Exact project key")
            elif domain == "context":
                route.add_argument("--bot", dest="bot_id", help="Validate this local bot ID")
