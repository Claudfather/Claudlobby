"""Public status and uptime routes over the existing native and Plane readers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3

from ..command_result import CommandFailure, CommandOutput


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..active_config import runtime_read_stamp, resolve_active_context
    from ..context import resolve_paths, generated_selectors
    from ..config_plan import PlanError
    from ..pause_record import pause_line, read_pause
    from ..status import collect_fleet_status, format_bot_detail, format_json, format_table
    from .orientation import _context

    try:
        paths = resolve_paths(root=getattr(args, "root", None), seed=getattr(args, "seed", False))
        if paths.package.installation is not None:
            fleet, _ = generated_selectors(fleet=args.fleet)
            context = resolve_active_context(root=paths.root, fleet=fleet, package=paths.package)
        else:
            context = _context(args)
        stamp = runtime_read_stamp(context.paths.root, package=context.paths.package)
    except (ActivationError, PlanError, OSError) as exc:
        raise CommandFailure("conflict", "current status configuration cannot be read") from exc
    release_id = stamp.release_id if stamp else None
    if args.public_command in {"fleet.utilization", "fleet.uptime"}:
        result = (_utilization(context, release_id) if args.public_command == "fleet.utilization"
                  else _uptime(args, context, stamp))
        if stamp is not None:
            stamp.check(context.paths.root, package=context.paths.package)
            result.data.update(stamp.provenance)
        return result

    if args.public_command == "bot.status" and args.bot_id not in context.fleet.bots:
        raise CommandFailure("not_found", "bot is not declared in the selected fleet")
    if args.public_command == "bot.status":
        # One bot: probe only its own tmux/service and select its heartbeat;
        # the switch header is a fleet-table concern this view never renders.
        statuses = collect_fleet_status(context.fleet, context.paths, only=args.bot_id)
        status = next((row for row in statuses if row.name == args.bot_id), None)
        if status is None:
            raise CommandFailure("unavailable", "declared bot status could not be collected")
        data = {"fleet": context.fleet.name,
                "bot": json.loads(format_json([status], context.fleet.name))["bots"][0]}
        lines = (format_bot_detail(status).rstrip(),)
    else:
        statuses = collect_fleet_status(context.fleet, context.paths)
        switch_states = None
        switch_note = None
        try:
            from ..switches import resolve
            switch_states = resolve(context.paths, context.fleet)
        except Exception:
            # Keep native/Plane status readable, without presenting an unread
            # switch set as an observed absence of disabled reactions.
            switch_note = "Switch states unavailable; inspect claudlobby host doctor --switches."
        data = json.loads(format_json(statuses, context.fleet.name, switch_states))
        lines = (format_table(statuses, context.fleet.name, switch_states).rstrip(),)
        if switch_note:
            data.update(switches_state="unavailable", switches_note=switch_note)
            lines += (switch_note,)
        pause = data["pause"] = read_pause(context.paths.root, context.fleet.name)
        if pause:
            lines = (pause_line(pause), *lines)
    if stamp is not None:
        stamp.check(context.paths.root, package=context.paths.package,
                    message="current configuration changed during status read")
        data.update(stamp.provenance)
        if stamp.kind == "git":
            data["running_source_revision"] = None
    return CommandOutput(data, release_id=release_id, lines=lines)


def _coverage_line(plane, window_s, family=None) -> str:
    """The coverage statement for an OPEN plane session (#1658).

    The uptime door routes through here so the wording and derivation live in
    `claudlobby/_runtime_scripts/plane-readers.py`, beside the plane's other SQL.

    Degrades to a plain note rather than raising: a door must not lose its
    answer because the sentence describing that answer could not be built.
    """
    try:
        first, last, rows = plane.pr.coverage(plane.conn, family, count=window_s is None)
        return plane.pr.coverage_line(first, last, rows, window_s)
    except Exception as exc:
        return coverage_unknown(exc)


def coverage_unknown(exc: Exception) -> str:
    """The note in place of the line. An install whose readers predate this call of
    `coverage()` says so, which is the same shape `brief` uses for a matcher older
    than its caller; any other error is named as it is."""
    if isinstance(exc, AttributeError) or "unexpected keyword argument" in str(exc):
        return ("coverage: unknown — the readers installed at this root predate"
                " this command's coverage line (#1658)")
    return f"coverage: unknown — {exc}"


def _uptime_update_stamp(installation):
    from ..git_update import update_record_stamp
    try:
        return update_record_stamp(installation)
    except OSError:
        return None


def _uptime_pauses(context, stamp):
    """Optional history only. A refused or incomplete read leaves uptime alone."""
    if not stamp or stamp.kind != "git":
        return None, {}

    from ..directory import MAX_DIRECTORY_BYTES, published_directory
    from ..git_update import read_update
    from ..operation_context import is_generated_caller
    from ..supervision_inventory import read_bounded_regular
    from ..update_services import fleet_update_pauses

    paths, fleet = context.paths, context.fleet.name
    try:
        installation = paths.package.installation
        token = _uptime_update_stamp(installation)
        if not token:
            return None, {}
        generated = is_generated_caller()
        if generated and published_directory(paths.root, fleet).stamp != stamp:
            return None, {}
        record = read_update(installation, reader=lambda path: read_bounded_regular(path, MAX_DIRECTORY_BYTES)[1])
        pauses = fleet_update_pauses(record, installation, stamp, fleet, include_recorder=not generated)
        if pauses:
            return token, dict.fromkeys(context.fleet.bots, pauses)
    except (CommandFailure, OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError,
            IndexError, OverflowError):
        pass
    return None, {}


def _gaps(context, moments, since, now) -> dict:
    """The stretches without a sample and the updates that ran in them (#2810), in the same fields for both commands."""
    from ..sample_gaps import MEANING, team_gaps

    gaps, unread = team_gaps(moments, since, now, getattr(context.paths.package, "installation", None))
    return {"gaps": gaps, "gaps_unread": unread, "gaps_meaning": MEANING}


def _uptime(args, context, stamp) -> CommandOutput:
    from ..brief import plane_session
    from ..sample_gaps import gap_lines
    from ..source_state import scan_dir, unreachable_line
    from ..uptime import WINDOWS, aggregate_fleet, entries_from_plane, format_table

    if args.bot is not None and args.bot not in context.fleet.bots:
        raise CommandFailure("not_found", "bot is not declared in the selected fleet")
    bots_dir = context.paths.runtime_bots
    probe, bot_dirs = scan_dir(bots_dir)
    if not probe.reachable:
        raise CommandFailure("unavailable", unreachable_line("the runtime bots dir", probe))
    windows = [args.window] if args.window else list(WINDOWS)
    plane, note = plane_session(context.paths, context.fleet.name)
    if plane is None:
        raise CommandFailure("unavailable", f"uptime Plane source is unavailable: {note}")
    now = datetime.now(timezone.utc)
    since = (now - max(WINDOWS.values())).isoformat()
    moments = []  # of every sample, whichever bot it is of

    def entries_for(bot_dir):
        entries = entries_from_plane(plane.pr, plane.conn, plane.fleet, bot_dir.name, since, restarts)
        moments.extend(at for at, state in entries if state != "RESTART")
        return entries

    try:
        token, pauses = _uptime_pauses(context, stamp)
        restarts = plane.pr.keepalive_restarts(plane.conn, plane.fleet, since)  # of every bot
        results = aggregate_fleet(
            bots_dir, windows=windows, bot_filter=args.bot, bot_dirs=bot_dirs,
            update_pauses=pauses,
            entries_for=entries_for)
        coverage = {w: _coverage_line(plane, WINDOWS[w].total_seconds()) for w in windows}
    except (plane.pr.PlaneUnreachable, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "uptime Plane source could not answer") from exc
    finally:
        plane.close()
    if token and _uptime_update_stamp(context.paths.package.installation) != token:
        # A new request can retain the very same configuration fingerprint.
        for windows_for_bot in results.values():
            for metrics in windows_for_bot.values():
                metrics["update_overlap_seconds"] = None
    display_window = args.window or "24h"
    meaning = ("uptime_pct is the share of observed time the session was up, observed_pct the share"
               " of the window observed; unobserved time is neither up nor down. restart_count counts"
               " restart episodes the bot was seen up just before; restarts_after_silence followed a"
               " longer stretch with no up sample. mtbr_seconds is the mean gap between counted restarts."
               " update_overlap_seconds counts only unobserved time overlapping verified monitor pauses"
               " in the current update. Null means unknown. Overlap establishes neither cause nor job success.")
    gaps = _gaps(context, moments, now - max(WINDOWS[w] for w in windows), now)
    data = {"fleet": context.fleet.name, "bots": results, "coverage": coverage,
            "source": "Plane keepalive samples and restart transitions", "meaning": meaning, **gaps}
    lines = (format_table(results, window=display_window),
             *gap_lines(gaps["gaps"], gaps["gaps_unread"], now - WINDOWS[display_window], args.bot),
             coverage[display_window])
    return CommandOutput(data, release_id=stamp.release_id if stamp else None, lines=lines)


def _utilization(context, release_id: str | None) -> CommandOutput:
    from dataclasses import asdict
    from ..sample_gaps import gap_lines
    from ..utilization import (PlaneUnreachable, compute_fleet_utilization, format_utilization_summary,
                               format_work_table, got_nothing)
    from ..work_shares import LONGEST, MEANING, WINDOWS

    now, moments = datetime.now(timezone.utc), []
    try:
        results = compute_fleet_utilization(context.paths.runtime_bots, context.paths, now=now, moments=moments,
                                            bot_names=sorted(context.fleet.bots), fleet=context.fleet.name)
    except PlaneUnreachable as exc:
        raise CommandFailure("unavailable", "utilization Plane source could not answer") from exc
    items = []
    for result in results:
        row = asdict(result)
        row["idle_since"] = result.idle_since.isoformat() if result.idle_since else None
        row["work_unresolved"] = result.work_unresolved
        for window in ("24h", "7d"):
            if row[f"observed_secs_{window}"] == 0:
                row[f"busy_pct_{window}"] = None
        items.append(row)
    meaning = "Busy share of observed BUSY/IDLE time; missing and UNKNOWN intervals are not idle."
    manager = context.fleet.manager
    nobody = {window: got_nothing(results, manager, window) for window in WINDOWS}
    gaps = _gaps(context, moments, now - LONGEST, now)
    return CommandOutput({"fleet": context.fleet.name, "items": items, "next_cursor": None,
                          "source": "Plane bot.heartbeat and canonical Task snapshot",
                          "meaning": meaning, "work_meaning": MEANING,
                          "got_nothing": {window: names for window, (names, _) in nobody.items()},
                          "work_unknown": nobody["7d"][1],
                          "summary": format_utilization_summary(results), **gaps},
                         release_id=release_id,
                         lines=(*format_work_table(results, manager),
                                *gap_lines(gaps["gaps"], gaps["gaps_unread"], now - LONGEST), meaning))
