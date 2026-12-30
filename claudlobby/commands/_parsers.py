"""Argparse registration: command implementations load only on dispatch."""

from __future__ import annotations

from importlib import import_module

import argparse


def _command(module: str, name: str):
    """Defer implementation imports until argparse has accepted the call."""
    def dispatch(args):
        handler = getattr(import_module(f".{module}", __package__), name)
        return handler(args)

    return dispatch


def _inventory_route(argv):
    """Recognize common inventory calls solely to limit parser construction.

    Argparse still parses the original arguments. Help, abbreviations, unknown
    options and all other commands use the complete command tree.
    """
    i = 0
    while i < len(argv):
        if argv[i] == "--json":
            i += 1
        elif argv[i] in ("--root", "--host", "--fleet") and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            i += 2
        else:
            break
    tail = argv[i:]
    if tail == ["host", "operator-stdio", "--json"]:
        return "host"
    if (len(tail) >= 2 and tail[0] in ("bot", "fleet") and tail[1] == "list"
            and all(arg == "--json" or (tail[0] == "bot" and arg == "--running") for arg in tail[2:])):
        return tail[0]
    return None


def register_subparsers(sub, argv=()) -> None:
    """Build the full CLI unless this invocation needs just one inventory route."""
    route = _inventory_route(argv)
    if route == "host":
        from ._release_parsers import register_release_subparsers
        return register_release_subparsers(sub, stdio_only=True)
    if route:
        from ._orientation_parsers import register_orientation_subparsers
        return register_orientation_subparsers(sub, list_only=route)

    from . import lazy

    update = sub.add_parser(
        "update", allow_abbrev=False, help="Update local software and keep published settings",
        description="Run the installed launcher on this computer to update software. "
                    "Pending settings stay on disk. Use claudlobby config apply to review them.")
    update.add_argument("--json", action="store_true", help="Print one result object")
    update.set_defaults(func=lazy(".releases"), public_command="update")

    canary = sub.add_parser("canary", help="Run isolated offline runtime fixtures")
    actions = canary.add_subparsers(dest="canary_action", required=True)
    for action, help_text in (("up", "Create a new two-bot fixture with its own recorder"),
                              ("list", "List this user's marked disposable fixtures"),
                              ("servers", "Observe both private canary servers"),
                              ("crash", "Make the offline worker exit once"),
                              ("manager", "Control the offline manager input in a legacy pulse fixture"),
                              ("clear", "Disarm recurring offline worker exits or clear simulated activity"),
                              ("tick", "Run one generated watchdog sweep on this fixture"),
                              ("down", "Stop and remove one marked fixture by ID")):
        route = actions.add_parser(action, help=help_text)
        if action == "up":
            route.add_argument("--tokenless-bridge", action="store_true",
                               help="Start only the tokenless manager. The worker lacks its required token")
            route.add_argument("--with-env-tiers", action="store_true",
                               help="Seed synthetic worker settings across the four private environment tiers")
            route.add_argument("--with-projects", action="store_true",
                               help="Seed clean and dirty local Git repositories for the worker pulse check")
            route.add_argument("--with-undeclared-dir", action="store_true",
                               help="Include an inert leftover directory for the roster check")
            route.add_argument("--worker-activity", choices=("turn", "tool", "held", "stalled", "limited"),
                               help="Model an active turn, recent Read, held draft, stall or usage limit")
            route.add_argument("--slow-manager", action="store_true",
                               help="Delay the offline manager's input prompt by three seconds at every launch")
            route.add_argument("--manager-dialog", action="store_true",
                               help="Show an unrecognized manager pane after a live reload")
            route.add_argument("--with-legacy-pulse", action="store_true",
                               help="Check sockets or alerts. Choose --fleet legacy, paired or outage "
                                    "and pulse one view per fresh fixture")
        if action in {"down", "servers", "crash", "clear", "manager", "tick"}:
            route.add_argument("id", metavar="ID", help="Exact identifier returned by canary up")
        if action == "manager":
            route.add_argument("control", choices=("hold-draft", "discard-draft", "ignore-input",
                                                   "hide-prompt", "accept-input"))
        if action == "clear":
            route.add_argument("--activity", action="store_true",
                               help="Return a held or stalled offline worker to an empty prompt")
        if action == "crash":
            fault = route.add_mutually_exclusive_group()
            fault.add_argument("--server", action="store_true", help="Stop only the private tmux server of the offline worker")
            fault.add_argument("--repeat", action="store_true", help="Also exit after each launch until cleared")
        route.add_argument("--json", action="store_true", help="One schema-1 result")
        route.set_defaults(func=lazy(".canary"), public_command=f"canary.{action}")

    native_session = sub.add_parser("_native-session")
    native_session.add_argument("action", choices=("capture", "launch", "confirm"))
    native_session.add_argument("directory")
    native_session.add_argument("label")
    native_session.add_argument("tmpdir")
    def native_session_entry(args):
        from ..native_session import entry
        return entry(args)
    native_session.set_defaults(func=native_session_entry)

    # The runtime scripts' door to the handoff files a reader checks (#2924).
    handoff_files = sub.add_parser("_handoff-files")
    handoff_files.add_argument("action", choices=("watch", "resume", "recent"))
    handoff_files.add_argument("directory")
    handoff_files.add_argument("session", nargs="?")
    def handoff_files_entry(args):
        from ..handoff_file import entry
        return entry(args)
    handoff_files.set_defaults(func=handoff_files_entry)

    from ._release_parsers import register_release_subparsers
    register_release_subparsers(sub)
    from ._orientation_parsers import register_orientation_subparsers
    register_orientation_subparsers(sub)
    from ._library_parsers import register_library_subparsers
    register_library_subparsers(sub)
    from ._connector_parsers import register_connector_subparsers
    register_connector_subparsers(sub)

    pb = sub.add_parser(
        "brief",
        help="Read a bot's active fleet mission, canonical work, workstreams, reports and alerts",
    )
    pb.add_argument("--bot", help="Read this active-fleet bot's view (defaults to caller or fleet manager)")
    pb.add_argument("--json", action="store_true", help="One schema-1 result containing a schema-3 brief")
    pb.add_argument("--usage-since", metavar="DURATION",
                    help="Include bounded viewer transcript usage for up to 7d (for example 24h)")
    pb.add_argument("--startup-wait", type=int, metavar="SECONDS",
                    help="Wait 1–300 seconds for this selected late startup to become active; "
                         "read the brief once afterward (not available with --boot)")
    pb.add_argument("--start", action="store_true",
                    help="An answer of limited size for a fresh session: whole counts, the most urgent rows, and "
                         "the command for each list that is cut (not with --boot or --usage-since)")
    pb.add_argument(
        "--boot",
        action="store_true",
        help="Render the SessionStart boot payload (#1102 R3/M1): work "
        "lines + empty-state provenance + door line, token-capped — the "
        "composed hook's mode, never the full brief",
    )
    from ..command_result import execute

    def _brief_dispatch(args):
        return execute("brief", lambda: _command("brief_read", "dispatch")(args),
                       json_output=args.json)

    pb.set_defaults(func=_brief_dispatch, public_command="brief")

    from ._workstream_parsers import register_workstream_subparsers
    register_workstream_subparsers(sub)

    from ._checkin_parsers import register_checkin_subparsers
    register_checkin_subparsers(sub)

    pt = sub.add_parser("task", help="Read and operate on fleet-owned work")
    t_sub = pt.add_subparsers(dest="task_action", required=True)

    from ._task_read_parsers import register_task_read_subparsers
    assignment_children = register_task_read_subparsers(sub, t_sub)
    from ._task_write_parsers import register_task_write_subparsers
    register_task_write_subparsers(t_sub, assignment_children)

    tick = sub.add_parser("_task-recheck-tick")
    tick.add_argument("tick_fleet", metavar="FLEET")
    tick.set_defaults(func=_command("task_recheck", "tick"))

    answers_tick = sub.add_parser("_answers-tick")
    answers_tick.add_argument("tick_fleet", metavar="FLEET")
    answers_tick.set_defaults(func=_command("task_questions", "tick"))

    waiting_tick = sub.add_parser("_waiting-messages-tick")
    waiting_tick.add_argument("tick_fleet", metavar="FLEET")
    waiting_tick.set_defaults(func=_command("waiting_messages", "tick"))

    boot_tick = sub.add_parser("_host-boot-tick")
    boot_tick.set_defaults(func=_command("host_boots", "tick"))

    creds_tick = sub.add_parser("_creds-check-tick")
    creds_tick.add_argument("tick_fleet", metavar="FLEET")
    creds_tick.set_defaults(func=_command("host_credentials", "tick"))

    copies_tick = sub.add_parser("_connector-copies-tick")
    copies_tick.add_argument("tick_fleet", metavar="FLEET")
    copies_tick.set_defaults(func=_command("host_env_cache", "tick"))

    summary_tick = sub.add_parser("_session-export-tick")
    summary_tick.add_argument("tick_fleet", metavar="FLEET")
    summary_tick.add_argument("--dry-run", action="store_true")
    summary_tick.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    summary_tick.set_defaults(func=_command("session_export", "tick"))

    from ._message_read_parsers import register_message_read_subparsers
    message_children = register_message_read_subparsers(sub)
    from ._message_write_parsers import register_message_write_subparsers
    register_message_write_subparsers(message_children)
    from ._request_read_parsers import register_request_read_subparsers
    register_request_read_subparsers(sub)

    from ._event_read_parsers import register_event_read_subparsers
    register_event_read_subparsers(sub)

    # --- observable plane (Phase 1 kernel) ---
    pp = sub.add_parser("plane", help="Observable-plane operations")
    psub = pp.add_subparsers(dest="plane_action", required=True)
    for action in ("emit", "emit-batch"):
        pe = psub.add_parser(action, help="Validated Plane ingest" if action == "emit"
                             else "Atomic multi-event Plane ingest")
        if action == "emit":
            pe.add_argument("event_type", help="Plane event family")
        pe.add_argument("--file", required=True, help="Request JSON path, or '-' for stdin")
        pe.add_argument("--require-commit", action="store_true",
                        help="Refuse instead of spooling a conditional mutation")
        pe.add_argument("--json", action="store_true", help="Schema-1 result")

        def _emit_dispatch(args):
            from ..command_result import execute
            action = args.plane_action
            return execute(f"plane.{action}",
                           lambda: _command("plane_emit", "dispatch")(args),
                           json_output=args.json)

        pe.set_defaults(func=_emit_dispatch, public_command=f"plane.{action}")
    ps = psub.add_parser("status", help="Kernel health: db, counts, spool")
    ps.add_argument("--json", action="store_true", help="Schema-1 result")

    def _status_dispatch(args):
        from ..command_result import execute
        return execute("plane.status", lambda: _command("plane_status", "dispatch")(args),
                       json_output=args.json)

    ps.set_defaults(func=_status_dispatch, public_command="plane.status")
    pd = psub.add_parser("doctor", help="Kernel health rungs with structured attention")
    pd.add_argument("--json", action="store_true", help="One schema-1 result with diagnostic rungs")
    pd.set_defaults(func=_command("plane", "cmd_plane_doctor"), public_command="plane.doctor")
    pv = psub.add_parser("serve", help="Run the ingest daemon (foreground)")
    pv.add_argument("--socket", help="Socket path override (default: state/plane/ingest.sock)")
    pv.add_argument("--drain-interval", default="600",
                    help="Seconds between spool drains (default 600)")
    pv.set_defaults(func=_command("plane", "cmd_plane_serve"))
    pvw = psub.add_parser("view", help="Serve this computer's local reads (read-only JSON on localhost)")
    pvw.add_argument("--host", default="127.0.0.1",
                     help="Bind address (default 127.0.0.1; any other address is for development)")
    pvw.add_argument("--port", type=int, default=8899, help="Bind port (default 8899)")
    pvw.set_defaults(func=_command("plane", "cmd_plane_view"))
    psc = psub.add_parser("schema", help="Export JSON Schemas (envelope + families)")
    psc.set_defaults(func=_command("plane", "cmd_plane_schema"))
    ppr = psub.add_parser(
        "prune",
        help="Age out raw metric_samples, and tool_call and wip_uncommitted"
        " events, past the retention window (30d; never the ledger)")
    ppr.add_argument("--days", type=int, default=None,
                     help="Retention window in days (default 30)")
    ppr.add_argument("--dry-run", action="store_true",
                     help="Say what the clean-up would do, without doing it")
    ppr.add_argument("--json", action="store_true", help="Schema-1 result")

    def _prune_dispatch(args):
        from ..command_result import execute
        return execute("plane.prune", lambda: _command("plane_maintenance", "prune")(args),
                       json_output=args.json)

    ppr.set_defaults(func=_prune_dispatch, public_command="plane.prune")
    pex = psub.add_parser(
        "expire",
        help="Attention expiry sweep: emit `expired` for assignments overdue"
        " past the horizon (7d) with no task event in it (a Lane-B fact through ingest, idempotent)")
    pex.add_argument("--after-days", type=int, default=None,
                     help="Days an overdue assignment must be QUIET (no task"
                     " event) before it expires (default 7; 0 = anything overdue"
                     " and silent right now — sharp)")
    pex.add_argument("--dry-run", action="store_true",
                     help="Report the count without emitting")
    pex.add_argument("--json", action="store_true", help="Schema-1 result")

    def _expire_dispatch(args):
        from ..command_result import execute
        return execute("plane.expire", lambda: _command("plane_expire", "dispatch")(args),
                       json_output=args.json)

    pex.set_defaults(func=_expire_dispatch, public_command="plane.expire")
    psm = psub.add_parser(
        "samples",
        help="One metric_samples family (host.load, host.mem_available_mb, ...)"
        " for one subject over a window; read-only, the plane released before"
        " anything prints")
    psm.add_argument("metric", help="the family, e.g. host.mem_available_mb")
    psm.add_argument("--subject", default=None,
                     help="the subject's alias (default: the only one of its kind)")
    psm.add_argument("--kind", default=None,
                     help="the subject's kind (default: host for a host.* family)")
    psm.add_argument("--since", default="1h",
                     help="window start: 24h, 7d, 30m, or an ISO instant, a naive one"
                     " being UTC (default 1h)")
    psm.add_argument("--until", default=None,
                     help="window end, same grammar (default: now)")
    psm.add_argument("--json", action="store_true", help="Schema-1 result")

    def _samples_dispatch(args):
        from ..command_result import execute
        return execute("plane.samples", lambda: _command("plane", "samples_dispatch")(args),
                       json_output=args.json)

    psm.set_defaults(func=_samples_dispatch, public_command="plane.samples")
    prg = psub.add_parser(
        "registry",
        help="Registry lane reads: current state, history, changes, verify")
    prg.add_argument("--type", choices=(
        "host", "vault", "fleet", "bot", "project", "library_item"),
        help="Filter current listing by entity type")
    # DELIBERATELY NOT --fleet: that dest is the global overlay selector
    # (_resolve_paths consumes it), and sharing it made a legal db-scope
    # query refuse unless a whole overlay existed by that name (gauntlet,
    # probed). --verify uses the GLOBAL --fleet, which it genuinely needs.
    prg.add_argument("--scope", dest="scope_fleet", metavar="FLEET",
                     help="Filter the listing by fleet scope (a db fact —"
                     " needs no overlay)")
    mode = prg.add_mutually_exclusive_group()
    mode.add_argument("--show", metavar="ALIAS",
                      help="One entity's current payload (alias or uid)")
    mode.add_argument("--history", metavar="ALIAS",
                      help="One entity's SCD windows (alias or uid)")
    mode.add_argument("--changes", type=int, nargs="?", const=20,
                      metavar="N", help="Recent field-level changes"
                      " (default 20)")
    mode.add_argument("--verify", action="store_true",
                      help="Hash-verify the projection against the"
                      " re-derived estate (root-mode fleet.yaml, or the"
                      " global --fleet <name> for an overlay)")
    prg.add_argument("--json", action="store_true", help="Schema-1 result")

    def _registry_dispatch(args):
        from ..command_result import execute
        return execute("plane.registry", lambda: _command("plane_registry", "dispatch")(args),
                       json_output=args.json)

    prg.set_defaults(func=_registry_dispatch, public_command="plane.registry")
    psp = psub.add_parser("spool", help="Inspect/drain the emit spool")
    psp.add_argument("spool_action", choices=["list", "inspect", "retry", "quarantine"])
    psp.add_argument("name", nargs="?", help="Spool file name (inspect/quarantine)")
    psp.add_argument("--quarantined", action="store_true",
                     help="list: the quarantine's entries, newest written first, with their times,"
                          " size, emptiness and reason (read-only)")
    psp.add_argument("--limit", type=int, default=None,
                     help="list --quarantined: entries per page (1-500, default 50)")
    psp.add_argument("--cursor", default=None, help="list --quarantined: continue after a next_cursor")
    psp.add_argument("--json", action="store_true", help="Schema-1 result")

    def _spool_dispatch(args):
        from ..command_result import execute
        return execute("plane.spool", lambda: _command("plane_maintenance", "spool")(args),
                       json_output=args.json)

    psp.set_defaults(func=_spool_dispatch, public_command="plane.spool")
