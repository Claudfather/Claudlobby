"""Dependency-light registration for release preparation and diagnosis."""

from importlib import import_module

from . import lazy
from ..command_result import SingleSelector, execute


def _dispatch(args):
    return execute(args.public_command,
                   lambda: import_module(".releases", __package__).dispatch(args),
                   json_output=args.json,
                   request_id=None)


def _dispatch_host(args):
    return execute(args.public_command,
                   lambda: import_module(".host", __package__).dispatch(args),
                   json_output=args.json, request_id=None)


def _dispatch_backup(args):
    return execute(args.public_command,
                   lambda: import_module(".host_backup", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_doctor(args):
    return execute(args.public_command,
                   lambda: import_module(".host_doctor", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_job(args):
    return execute(args.public_command,
                   lambda: import_module(".host_jobs", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_env_cache(args):
    return execute(args.public_command,
                   lambda: import_module(".host_env_cache", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_credentials(args):
    return execute(args.public_command,
                   lambda: import_module(".host_credentials", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_channels(args):
    return execute(args.public_command,
                   lambda: import_module(".host_channels", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_github_app(args):
    return execute(args.public_command,
                   lambda: import_module(".host_github_app", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_update(args):
    return execute(args.public_command,
                   lambda: import_module(".host_update", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_spec(args):
    return execute(args.public_command,
                   lambda: import_module(".host_spec", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_host_supervision(args):
    return execute(args.public_command,
                   lambda: import_module(".host_supervision", __package__).dispatch(args),
                   json_output=args.json)


def register_mission(commands):
    mission = commands.add_parser("mission", help="Review and change a team or member mission")
    actions = mission.add_subparsers(dest="action", required=True)
    for action, help_text in (("read", "Read the current authored mission"),
                              ("history", "Read the current mission and the earlier ones this computer kept"),
                              ("preview", "Preview a new mission and restart scope"),
                              ("recompose", "Apply the reviewed mission"),
                              ("status", "Read the original operation")):
        route = actions.add_parser(action, help=help_text)
        if action != "status":
            target = route.add_mutually_exclusive_group()
            target.add_argument("--team", action="store_const", const="team", dest="target",
                                help="Select the mission shared by every team member")
            target.add_argument("--bot", dest="target", type="bot:{}".format, metavar="NAME",
                                help="Select a team member by name")
        if action in ("preview", "recompose"):
            text = route.add_mutually_exclusive_group(required=True)
            text.add_argument("--mission")
            text.add_argument("--earlier", metavar="ID", help="Go back to a mission config mission history lists")
        if action in ("recompose", "status"):
            route.add_argument("--request-id", required=True)
        if action == "recompose":
            route.add_argument("--review", required=True, help="Review digest returned by preview")
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        route.set_defaults(func=_dispatch_mission, public_command=f"config.mission.{action}")


def _dispatch_mission(args):
    return execute(args.public_command, lambda: import_module(".mission", __package__).dispatch(args),
                   json_output=args.json, request_id=getattr(args, "request_id", None))


def _dispatch_config_explain(args):
    return execute(args.public_command,
                   lambda: import_module(".config_explain", __package__).dispatch(args),
                   json_output=args.json)


def _dispatch_config_validate(args):
    return execute(args.public_command,
                   lambda: import_module(".config_validation", __package__).dispatch(args),
                   json_output=args.json)


def _route(sub, name, command, help):
    parser = sub.add_parser(name, help=help)
    parser.add_argument("--json", action="store_true", help="One schema-1 result object")
    parser.set_defaults(func=_dispatch, public_command=command)
    return parser


def _register_operator_stdio(hosts):
    adapter = _route(hosts, "operator-stdio", "host.operator-stdio", "Serve one typed operator SSH request")
    adapter.set_defaults(func=lazy(".operator_stdio"))


def register_release_subparsers(sub, *, stdio_only=False):
    host = sub.add_parser("host", help="List known hosts, review SSH routes and manage this installation")
    hosts = host.add_subparsers(dest="host_command", required=True)
    if stdio_only:
        return _register_operator_stdio(hosts)
    listing = hosts.add_parser(
        "list", help="List known hosts offline, optionally scoped to a published fleet",
        description="List hosts offline. A configured route says nothing about approval or reachability.")
    listing.add_argument("--json", action="store_true", help="One schema-1 result object")
    listing.set_defaults(func=lazy(".host_list"), public_command="host.list")
    backup = hosts.add_parser("backup", help="Create, inspect or restore an owner-managed private recovery bundle")
    backups = backup.add_subparsers(dest="backup_command", required=True)
    for action in ("create", "inspect", "restore"):
        route = backups.add_parser(action, help=f"{action.capitalize()} an owner-managed backup")
        route.add_argument("destination" if action == "create" else "bundle", metavar="PATH")
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        if action == "restore":
            route.add_argument("--replacing-retired-host", action="store_true", required=True,
                               help="Confirm the original deployment is retired; never clone an active host identity")
        route.set_defaults(func=_dispatch_backup, public_command=f"host.backup.{action}")
    from ._setup_parsers import register_host_setup
    register_host_setup(hosts)
    from ._host_repos_parsers import register_host_repos
    register_host_repos(hosts)
    from ._host_owner_parsers import register_host_owner
    register_host_owner(hosts)
    add = _route(hosts, "add", "host.add", "Review an SSH account and bind its installation to one host label")
    add.add_argument("label", metavar="HOST")
    add.add_argument("--ssh", action=SingleSelector, metavar="ALIAS", help="SSH alias or DNS name (default: host label)")
    add.add_argument("--cli", action=SingleSelector, metavar="PATH", help="Absolute path to the stable launcher on the destination")
    add.set_defaults(func=lazy("..remote_operator"))
    _register_operator_stdio(hosts)
    spec = _route(hosts, "spec", "host.spec",
                  "Read this host's facts, each with its source, and what its OS can enforce; changes nothing")
    spec.set_defaults(func=_dispatch_host_spec)
    supervision = hosts.add_parser("supervision", help="Inspect the selected release's supervised units")
    supervision_actions = supervision.add_subparsers(dest="supervision_command", required=True)
    failed = supervision_actions.add_parser(
        "failed", help="List the owned host and fleet units that are failed now; changes nothing")
    failed.add_argument("--json", action="store_true", help="One schema-1 result object")
    failed.set_defaults(func=_dispatch_host_supervision, public_command="host.supervision.failed")
    stop = supervision_actions.add_parser("stop", help="Stop and de-enroll one exact supported job family")
    selected = stop.add_mutually_exclusive_group(required=True)
    selected.add_argument("--host-job", metavar="NAME")
    selected.add_argument("--fleet-job", metavar="NAME")
    stop.add_argument("--json", action="store_true")
    stop.set_defaults(func=_dispatch_host_supervision, public_command="host.supervision.stop")
    reap = supervision_actions.add_parser("reap-orphans", help="Reap stale units in declared bot directories")
    reap.add_argument("--bot", metavar="BOT", help="Limit to one declared bot")
    mode = reap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="List stale units without removing them")
    mode.add_argument("--apply", action="store_true", help="Remove stale units")
    reap.add_argument("--json", action="store_true", help="One schema-1 result object")
    reap.set_defaults(func=_dispatch_host_supervision, public_command="host.supervision.reap-orphans")
    env = hosts.add_parser("env", help="Inspect the runtime's environment tier paths")
    envs = env.add_subparsers(dest="env_command", required=True)
    tiers = envs.add_parser("tiers", help="List host, root, fleet, and bot .env tiers without values")
    tiers.add_argument("--bot", help="Declared bot whose .env tier to include")
    tiers.add_argument("--json", action="store_true", help="One schema-1 result object")
    tiers.set_defaults(func=_dispatch_host_env_cache, public_command="host.env.tiers")
    usage = hosts.add_parser("usage-reading", help="Write down or show the weekly-limit figure that a person read")
    readings = usage.add_subparsers(dest="usage_reading_command", required=True)
    write = readings.add_parser(
        "record", help="Write down what you read; every manager's full brief shows it with its age",
        description="Write down how much of the week's limit is used, as you read it. The full brief of every manager "
                    "on this computer shows it with its age, until you write another or the week is over. The short "
                    "brief at a bot's start leaves it out. Nobody asks the provider, and no sign-in is read.")
    write.add_argument("--used", type=int, required=True, metavar="PERCENT",
                       help="The figure, a whole number from 0 to 100")
    write.add_argument("--source", required=True, help='Where you read it, for example "usage page"')
    write.add_argument("--read-at", metavar="TIME",
                       help="When you read it, with its zone: 2026-01-05T08:31+01:00 (default: now)")
    write.add_argument("--resets-at", metavar="TIME",
                       help="When the week starts again (default: the reading counts for 7 days)")
    write.add_argument("--login", metavar="LABEL",
                       help="A short label of your own, when this computer uses several logins")
    show = readings.add_parser("show", help="Show the readings that stand now, with their age")
    for route, action in ((write, "record"), (show, "show")):
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        route.set_defaults(func=lazy(".host_usage_reading"), public_command=f"host.usage-reading.{action}")
    holding = hosts.add_parser("hold", help="Hold new heavy runs on this computer for a while, or lift the hold")
    holds = holding.add_subparsers(dest="hold_command", required=True)
    held = holds.add_parser(
        "set", help="Stop new heavy runs until a time; runs under way finish",
        description="Operator only. While the hold stands, no new heavy run starts that asks this computer's "
                    "heavy-job slot: a bot with heavy_slot: true, and any `heavy-slot.py run`. A run under way "
                    "finishes. The hold ends by itself, and a second `set` replaces it.")
    held.add_argument("--reason", required=True, metavar="TEXT",
                      help="Why, in one line. `heavy-slot.py status` shows it to you; a refusal does not carry it")
    held.add_argument("--by", required=True, metavar="NAME", help="Who holds, recorded with the hold")
    held.add_argument("--minutes", type=int, metavar="N", help="How long it stands, 1 to 1440 (default: 60)")
    lifted = holds.add_parser("lift", help="Lift the host hold; a render hold is another thing")
    lifted.add_argument("--by", required=True, metavar="NAME", help="Who lifts it, recorded")
    for route, action in ((held, "set"), (lifted, "lift")):
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        route.set_defaults(func=lazy(".host_hold"), public_command=f"host.hold.{action}")
    boots = hosts.add_parser("boots", help="Each start of this computer on record, and how the start before it ended",
                             description="The hourly health check puts each start of this computer on record once. "
                                         "This prints them, newest first. It changes nothing.")
    boots.add_argument("--json", action="store_true", help="One schema-1 result object")
    boots.set_defaults(func=lazy(".host_boots"), public_command="host.boots")
    cache = hosts.add_parser("cache", help="Prepare host-shared MCP package caches")
    caches = cache.add_subparsers(dest="cache_command", required=True)
    warm = caches.add_parser("warm", help="Pre-download npx and uvx packages used by the fleet")
    warm.add_argument("--dry-run", action="store_true", help="Identify packages without downloading")
    warm.add_argument("--json", action="store_true", help="One schema-1 result object")
    warm.set_defaults(func=_dispatch_host_env_cache, public_command="host.cache.warm")
    job = hosts.add_parser("job", help="Inspect or request selected host jobs")
    jobs = job.add_subparsers(dest="job_command", required=True)
    for action in ("list", "show"):
        route = jobs.add_parser(action, help=f"{action.capitalize()} effective host jobs")
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        if action == "show":
            route.add_argument("name", help="Packaged host job name, e.g. plane-prune")
        route.set_defaults(func=_dispatch_host_job, public_command=f"host.job.{action}")
    status = jobs.add_parser("status", help="Which timed jobs ran when planned, and which were missed")
    status.add_argument("--json", action="store_true", help="One schema-1 result object")
    status.set_defaults(func=_dispatch_host_job, public_command="host.job.status")
    run = jobs.add_parser("run", help="Request one selected, enabled host timer job")
    run.add_argument("name", help="Packaged host timer job name")
    run.add_argument("--json", action="store_true", help="One schema-1 result object")
    run.set_defaults(func=_dispatch_host_job, public_command="host.job.run")
    credentials = hosts.add_parser("credentials", help="Check or reconcile selected-fleet credentials")
    credential_actions = credentials.add_subparsers(dest="credential_command", required=True)
    reconcile = credential_actions.add_parser(
        "reconcile", help="Compare declared credentials, stored tiers and equipped consumers")
    reconcile.add_argument("--json", action="store_true", help="One schema-1 result object")
    reconcile.set_defaults(func=_dispatch_host_credentials, public_command="host.credentials.reconcile")
    check = credential_actions.add_parser(
        "check", help="Test every key the selected fleet's bots need, record the answers and send what they call for")
    check.add_argument("--json", action="store_true", help="One schema-1 result object")
    check.set_defaults(func=_dispatch_host_credentials, public_command="host.credentials.check")
    channels = hosts.add_parser("channels", help="Inspect or explicitly approve managed channel plugins")
    channel_actions = channels.add_subparsers(dest="channel_command", required=True)
    for action in ("check", "approve"):
        route = channel_actions.add_parser(action, help=(
            "Inspect managed Telegram channel approvals" if action == "check" else
            "Add official and fork Telegram approvals to managed settings"))
        route.add_argument("--json", action="store_true", help="One schema-1 result object")
        route.set_defaults(func=_dispatch_host_channels, public_command=f"host.channels.{action}")
    github_app = hosts.add_parser("github-app", help="Configure or mint a host GitHub App identity")
    github_actions = github_app.add_subparsers(dest="github_app_command", required=True)
    setup = github_actions.add_parser("setup", help="Validate App identity and write its host config")
    for flag in ("app-id", "installation-id", "private-key", "slug"):
        setup.add_argument(f"--{flag}", required=True)
    setup.add_argument("--config-path", metavar="PATH")
    setup.add_argument("--no-write-config", action="store_true")
    setup.add_argument("--json", action="store_true", help="One schema-1 result object")
    setup.set_defaults(func=_dispatch_host_github_app, public_command="host.github-app.setup")
    token = github_actions.add_parser("token", help="Print one fresh App installation token")
    token.add_argument("--json", action="store_true", help="One schema-1 result object containing the token")
    token.set_defaults(func=_dispatch_host_github_app, public_command="host.github-app.token")
    github = hosts.add_parser("github", help="Link GitHub to this computer itself, for no team, and see what it reaches")
    links = github.add_subparsers(dest="github_command", required=True)
    link = _route(links, "link", "host.github.link", "Link one of your accounts at GitHub, in a window on this computer's screen")
    link.add_argument("--existing", action="store_true",
                      help="With no window, by a GitHub App that you made: asks for its ID and its key file, and saves on your yes")
    link.set_defaults(func=lazy(".host_github"))
    projects = _route(links, "list", "host.github.list", "Ask GitHub now which of your projects this computer reaches")
    projects.add_argument("word", nargs="?", default="", metavar="WORD", help="Only those that have WORD in their name")
    projects.set_defaults(func=lazy(".host_github"))
    update = hosts.add_parser("update", help="Run selected host runtime or sibling update owners")
    updates = update.add_subparsers(dest="update_command", required=True)
    runtime = updates.add_parser("runtime", help="Run the configured Claude Code binary update once")
    runtime.add_argument("--json", action="store_true", help="One schema-1 result object")
    runtime.set_defaults(func=_dispatch_host_update, public_command="host.update.runtime")
    siblings = updates.add_parser("siblings", help="Fast-forward guarded sibling release checkouts")
    siblings.add_argument("--dry-run", action="store_true", help="Report without a checkout merge or notices")
    siblings.add_argument("--json", action="store_true", help="One schema-1 result object")
    siblings.set_defaults(func=_dispatch_host_update, public_command="host.update.siblings")
    history = _route(updates, "history", "host.update.history",
                     "List the versions of Claudlobby that were on this computer, and when")
    history.add_argument("--as-of", metavar="TIME",
                         help="Only the version that was there at TIME, which needs its zone "
                              "(2026-12-23T00:00:00+01:00), has passed and is not before the record's start")
    history.set_defaults(func=lazy(".host_update_history"))
    doctor = _route(hosts, "doctor", "host.doctor", "Diagnose configured fleets on this host")
    doctor.set_defaults(func=_dispatch_doctor)
    doctor.add_argument("--switches", action="store_true", help="Only show resolved opt-in/out switches")
    doctor.add_argument("--markdown", action="store_true", help="With --switches, render documentation tables")
    doctor.add_argument("--no-delivery", dest="delivery", action="store_false", default=True,
                        help="Skip repository delivery probes, reporting that evidence as unchecked")
    doctor.add_argument("--live", action="store_true",
                        help="Test each key the fleet declares with its provider now, naming the "
                             "addresses first; without it doctor reads the last recorded key check "
                             "and contacts no provider to test one")
    _route(hosts, "releases", "host.releases", "Verify installed releases and report selection")
    status = _route(hosts, "status", "host.status", "Inspect recorded state and passive cold-host prerequisites; no setup effects")
    status.set_defaults(func=_dispatch_host)
    config = sub.add_parser("config", help="Stage and inspect configuration proposals")
    configs = config.add_subparsers(dest="config_command", required=True)
    register_mission(configs)
    _route(configs, "apply", "config.apply", "Review and apply settings on this computer without changing software")
    bots = _route(configs, "bots", "config.bots", "List authored bots in the selected fleet or seed")
    bots.set_defaults(func=lazy(".orientation"))
    explain = configs.add_parser("explain", help="Explain environment tiers or supported fleet/bot scalar sources without values")
    explain.add_argument("key", nargs="?", metavar="KEY",
                         help="Environment variable or fleet.FIELD / bot.FIELD; omit to list environment variables")
    explain.add_argument("--bot", metavar="BOT", help="Select a declared bot for bot fields or its environment tier")
    explain.add_argument("--json", action="store_true", help="One schema-1 result object")
    explain.set_defaults(func=_dispatch_config_explain, public_command="config.explain")
    validate = configs.add_parser("validate", help="Validate authored config, or audit composed runtime with --runtime")
    validate.add_argument("--strict", action="store_true", help="Fail on warnings")
    validate.add_argument("--runtime", action="store_true",
                          help="Audit rendered grants, isolation and runtime-owned sources instead of authored config")
    validate.add_argument("--bot", metavar="BOT", help="Limit --runtime audit to one declared bot")
    validate.add_argument("--warn-baseline", metavar="FILE",
                          help="Fail when a warning category is new or has grown since FILE was written")
    validate.add_argument("--write", action="store_true",
                          help="With --warn-baseline, record warning categories to FILE")
    validate.add_argument("--json", action="store_true", help="One schema-1 result object")
    validate.set_defaults(func=_dispatch_config_validate, public_command="config.validate")
    diff = _route(configs, "diff", "config.diff", "Inspect staged changes or current rendered drift without secret bytes")
    diff.add_argument("fingerprint", nargs="?", metavar="FINGERPRINT",
                      help="Pending Git render fingerprint; omit for committed output drift")
    diff.add_argument("--bot", metavar="BOT", help="Limit current drift to one declared bot")

    migration = sub.add_parser("migration", help="Inspect migration evidence or migrate workstreams")
    migrations = migration.add_subparsers(dest="migration_command", required=True)
    status = _route(migrations, "status", "migration.status", "Actual SQL version and recorded activation evidence")
    status.add_argument("--activation", metavar="ID", help="Inspect one named host activation")
    from ._migration_parsers import register_converter_subparsers
    register_converter_subparsers(migrations)
