"""Public commands for the runtime validation fixture."""
import os
from pathlib import Path
import subprocess

from .. import canary
from ..resources import get_resources
from ..command_result import CommandFailure, CommandOutput


def dispatch(args):
    # A stable launcher always supplies its own root. It can supply the
    # candidate code but never selects a canary destination.
    if (args.fleet or args.seed or (args.root is not None and
            (not os.environ.get("CLAUDLOBBY_INSTALLATION")
             or get_resources().installation.data_root != Path(args.root)))):
        raise CommandFailure("invalid_argument", "canary takes no root, fleet or seed selector")
    try:
        if args.canary_action == "list":
            rows = list(canary.listing())
            return CommandOutput({"items": rows}, lines=tuple(f"{r['id']}  {r['root']}" for r in rows)
                                 or ("No disposable canaries.",))
        if args.canary_action == "up":
            data = canary.up(with_undeclared_dir=args.with_undeclared_dir, worker_activity=args.worker_activity,
                             manager_dialog=args.manager_dialog, slow_manager=args.slow_manager,
                             with_env_tiers=args.with_env_tiers, tokenless_bridge=args.tokenless_bridge,
                             with_legacy_pulse=args.with_legacy_pulse, with_projects=args.with_projects)
            state = "running" if "worker" in data["start_seconds"] else "manager running, worker deferred"
            return CommandOutput(data, lines=(f"Canary {data['id']} {state} at {data['root']}",
                                              f"Private CLI {data['cli']}",
                                              f"Remove with claudlobby canary down {data['id']}"))
        if args.canary_action == "servers":
            data = canary.exercise(args.id, "servers")
            lines = tuple(f"{name}  socket={row['socket']}  pane={row['pane']}" if row else f"{name}  closed"
                          for name, row in data["servers"].items())
            return CommandOutput(data, lines=lines)
        if args.canary_action in {"crash", "clear", "manager", "tick"}:
            data = canary.exercise(args.id, args.canary_action, repeat=getattr(args, "repeat", False),
                                   server=getattr(args, "server", False), activity=getattr(args, "activity", False),
                                   control=getattr(args, "control", None))
            return CommandOutput(data, lines=(f"Canary {args.id} {data['outcome']}",))
        return CommandOutput(canary.down(args.id), lines=(f"Removed canary {args.id}",))
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise CommandFailure("not_found", "canary or required resource not found") from exc
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        raise CommandFailure("conflict", f"canary refused: {exc}") from exc
