"""Host env-tier inspection and MCP cache warming through their existing owners."""

from __future__ import annotations

import contextlib
import os
import subprocess
import time
from pathlib import Path

from ..command_result import CommandFailure, CommandOutput


def daily_download(root: Path, fleet: str) -> Path:
    """What a fleet's ``connector-copies`` job is at, while it runs: its pid,
    when it began, and the package it is installing. fleet-pulse reports one
    that a day later is still at the same package, and `host doctor` names it."""
    return root / "state/connector-copies.inflight" / fleet


def running_download(root: Path, fleet: str) -> dict[str, str]:
    """`daily_download`'s record while the job that wrote it runs, else {}. A killed
    job leaves its record, and its pid can be another program's since, so that
    process's command line must name the job, as fleet-pulse asks too."""
    try:
        record = dict(line.split("=", 1) for line in daily_download(root, fleet).read_text().splitlines())
        command = subprocess.run(["ps", "-ww", "-o", "args=", "-p", record["pid"]],
                                 capture_output=True, text=True, errors="replace").stdout
    except (OSError, ValueError, KeyError):
        return {}
    return record if "_connector-copies-tick" in command else {}


@contextlib.contextmanager
def _recorded(root: Path, fleet: str):
    """Keep `daily_download`'s record while the job runs; yields the step to call."""
    record = daily_download(root, fleet)
    record.parent.mkdir(parents=True, exist_ok=True)
    began = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        yield lambda label: record.write_text(f"pid={os.getpid()}\nstarted={began}\nstep={label}\n")
    finally:
        record.unlink(missing_ok=True)


def tick(args) -> int:
    """The daily ``connector-copies`` job for one fleet: `host cache warm`, and
    its lines in the job's log. A job of its own, so a download that never ends
    holds up neither the daily reload nor an update."""
    from ..command_result import execute

    args.fleet, args.seed, args.dry_run = args.tick_fleet, None, False
    args.public_command = "host.cache.warm"
    return execute("host.cache.warm", lambda: dispatch(args, daily=True), json_output=False)


def dispatch(args, *, daily: bool = False) -> CommandOutput:
    from ..context import load_context, resolve_paths

    try:
        paths = resolve_paths(root=Path(args.root).expanduser() if args.root else None,
                              fleet=args.fleet, seed=args.seed)
        if args.public_command == "host.env.tiers":
            from ..env_tiers import ResolverUnavailable, read_tiers

            try:
                if args.bot:
                    load_context(paths, bot=args.bot)
                tiers = read_tiers(paths, bot_name=args.bot)
            except ResolverUnavailable as exc:
                raise CommandFailure("unavailable", f"env tier resolver unavailable: {exc}") from exc
            rows = [{"tier": tier.tier, "path": str(tier.path) if tier.path else None,
                     "state": tier.state} for tier in tiers]
            return CommandOutput({"tiers": rows, "fleet": args.fleet, "bot": args.bot},
                                 lines=tuple(f"{row['tier']}\t{row['path'] or '-'}\t{row['state']}"
                                             for row in rows))

        from .core import cmd_warm_cache

        context = load_context(paths)
        summary: dict = {}
        with _recorded(paths.root, args.fleet) if daily else contextlib.nullcontext() as step:
            rc = cmd_warm_cache(args, paths=paths, fleet=context.fleet, summary=summary, step=step)
        if rc:
            raise CommandFailure("unavailable", "MCP cache warm did not complete for every package",
                                 data=summary)
        packages = summary.get("packages", [])
        count = len(packages)
        action = "identified" if args.dry_run else "processed"
        return CommandOutput(summary, lines=(f"{action} {count} MCP package(s); "
                                             f"{len(summary.get('unreadable', []))} unreadable server(s)",))
    except (ValueError, FileNotFoundError) as exc:
        raise CommandFailure("invalid_argument", f"invalid host scope or fleet declaration: {exc}") from exc
