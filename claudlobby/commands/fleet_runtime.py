"""Public selected-fleet lifecycle and read-only reconciliation."""

from __future__ import annotations

from dataclasses import asdict
import shlex

from ..command_result import CommandFailure, CommandOutput
from ..runtime_admission import runtime_provenance
from ..stop_request import NOBODY_LOOKS
from .bot_runtime import (drift_cause, exiting_hint, failure_cause, lead_line, lifecycle_notes, native_state_refusal,
                          restart_notes, restart_unrecorded, stopping_lines)


def _cancel_data(result) -> dict:
    return {"bots": [{"bot": bot, "outcome": outcome} for bot, outcome in result.bots],
            **({"lead_kept": result.lead_kept} if result.lead_kept else {})}


def _left_out_line(row, done: str) -> str:
    """The bot's line when a note kept it out of the sweep."""
    from ..leave_alone import refusal

    return f"{row.fleet}/{row.bot}: {refusal(row.bot, done, **row.left_alone).removeprefix(f'{row.bot} is ')}"


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..context import resolve_paths
    from ..fleet_operations import (FleetLifecycleError, reconcile_fleet,
                                    set_fleet_running)
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError
    from ..bot_operations import SessionStillExiting
    from ..supervision_inventory import InventoryError, SessionExiting

    action = args.public_command.removeprefix("fleet.")
    if args.seed:
        raise CommandFailure("conflict", "fleet runtime requires an active host")
    if action not in {"start", "stop", "restart", "reconcile", "reload", "pulse"}:
        raise CommandFailure("invalid_argument", "unsupported fleet runtime action")
    if action == "reconcile" and getattr(args, "workers", False):
        raise CommandFailure("invalid_argument", "reconcile covers every declared bot")
    data = {"fleet": args.fleet, "requested": action,
            "workers_only": bool(getattr(args, "workers", False)),
            "completed": [], "failed_bot": None, "failed_bots": []}
    start = f"fleet start{' --workers' if data['workers_only'] else ''}"
    try:
        root = resolve_paths(root=args.root).root
        if action == "pulse":
            from ..fleet_pulse import FleetPulseError, pulse_fleet
            try:
                result = pulse_fleet(root=root, fleet=args.fleet)
            except FleetPulseError as exc:
                data["native_outcome"] = "unknown" if exc.effect_attempted else "unattempted"
                raise CommandFailure(exc.code, str(exc), data=data) from exc
            data = {"fleet": result.fleet, "release_id": result.release_id,
                    "tick": "completed", "bot_health": "not_asserted",
                    "summary_path": str(result.summary_path), "summary": result.summary,
                    "stderr_tail": result.stderr_tail, **runtime_provenance(result)}
            lines = (f"{result.fleet}: pulse tick completed; inspect the summary and events "
                     "for bot health.", result.summary.rstrip())
        elif action == "reload":
            from ..fleet_reload import FleetReloadError, reload_fleet
            try:
                result = reload_fleet(root=root, fleet=args.fleet)
            except FleetReloadError as exc:
                data["native_outcome"] = "unknown" if exc.effect_attempted else "unattempted"
                raise CommandFailure(exc.code, str(exc), data=data) from exc
            data = {"fleet": result.fleet, "release_id": result.release_id,
                    "plugins_refreshed": list(result.plugins_refreshed),
                    "bots_marked": list(result.bots_marked),
                    "bots_marked_count": len(result.bots_marked),
                    "configuration_changed": False, "enrollment_changed": False, **runtime_provenance(result)}
            lines = (f"{result.fleet}: refreshed {len(result.plugins_refreshed)} plugin(s); "
                     f"marked {len(result.bots_marked)} running bot(s) for idle reload.",)
        elif action == "reconcile":
            result = reconcile_fleet(root=root, fleet=args.fleet)
            rows = [asdict(bot) for bot in result.bots]
            selection = ["--root", str(root)] if args.root is not None else []
            for row in rows:
                if row["state"] == "orphan":
                    row["repair"] = shlex.join(["claudlobby", *selection, "--fleet", result.fleet,
                                                "bot", "start", row["bot"], "--adopt"])
            data = {"fleet": result.fleet, "release_id": result.release_id, "bots": rows,
                    "source": "selected configuration and native inventory", **runtime_provenance(result)}
            lines = tuple(f"{result.fleet}/{row['bot']}: {row['state']} "
                          f"(declared={row['declared']}, enrolled={row['enrolled']}, "
                          f"native={row['native_active']}, session={row['session']})"
                          + (f"  {row['repair']}" if "repair" in row else "") for row in rows)
        elif getattr(args, "cancel", False):
            from ..fleet_stop import cancel_fleet_stop
            result = cancel_fleet_stop(root=root, fleet=args.fleet, workers_only=bool(args.workers))
            said = {"kept": "its stop is taken back; it keeps running.",
                    "begun": f"too late: it is already being stopped. {start} brings it back once it is down.",
                    "stopped": f"already stopped, and it stays so. {start} brings it back.",
                    "running": "no stop was waiting; it keeps running.",
                    "refused": "a person asked for this stop, so a bot cannot take it back."}
            return CommandOutput(
                {"fleet": result.fleet, "requested": action, "workers_only": result.workers_only,
                 **_cancel_data(result), "native_outcome": "unattempted"},
                lines=(*(f"{result.fleet}/{bot}: {said[outcome]}" for bot, outcome in result.bots),
                       *((lead_line(result),) if result.lead_kept else ())))
        else:
            if action == "stop":
                from ..fleet_stop import stop_fleet
                result = stop_fleet(root=root, fleet=args.fleet, workers_only=bool(getattr(args, "workers", False)),
                                    now=bool(getattr(args, "now", False)))
            else:
                result = set_fleet_running(root=root, fleet=args.fleet, action=action,
                                           workers_only=bool(getattr(args, "workers", False)))
            data = {"fleet": result.fleet, "release_id": result.release_id,
                    "requested": result.action, "workers_only": result.workers_only,
                    "completed": [asdict(bot) for bot in result.completed], "failed_bot": None, "failed_bots": [], **runtime_provenance(result)}
            # under each bot, what bot start or stop prints about its record (#2243)
            done = {"start": "started", "stop": "stopped", "restart": "restarted"}[action]
            lines = tuple(line for bot in result.completed for line in (
                stopping_lines(bot)[0] if bot.state == "stopping" else
                _left_out_line(bot, done) if bot.left_alone else
                f"{bot.fleet}/{bot.bot}: {bot.state}; readiness={bot.readiness}",
                *(f"{bot.fleet}/{bot.bot}: {note}" for note in (
                    *lifecycle_notes(bot), *(restart_notes(bot) if action == "restart" else ())))))
            if any(bot.left_alone for bot in result.completed):
                lines += ("To do it anyway, take the note away first: bot leave-alone BOT --end",)
            waiting = [bot for bot in result.completed if bot.state == "stopping"]
            if waiting:
                stop = f"fleet stop{' --workers' if result.workers_only else ''}"
                lines += (*((f"To stop them at once, run {stop} --now; to keep them running, run {stop} --cancel.",)
                            if not all(bot.stopping_fixed for bot in waiting) else ()),
                          *((NOBODY_LOOKS,) if any(bot.nobody_looks for bot in waiting) else ()))
        return CommandOutput(data, release_id=result.release_id, lines=lines)
    except FleetLifecycleError as exc:
        data["completed"] = [asdict(bot) for bot in exc.completed]
        data["failed_bot"], data["failed_bots"] = exc.bot, list(exc.failed)
        data["native_outcome"] = "unknown" if exc.effect_attempted else "unattempted"
        data["release_id"] = exc.release_id
        data.update(runtime_provenance(exc))
        message = str(exc)
        named = f"{message}; {exc.bot}" if len(exc.failed) > 1 else message  # the cause is the first one's
        # A stopped bot's session still exiting holds the sweep up for now (#2981).
        exiting = isinstance(exc.__cause__, (SessionExiting, SessionStillExiting))
        # So does another bot command, on any team of this computer: its refusal names it (#2228).
        busy = getattr(exc.__cause__, "busy", False)
        if busy or isinstance(exc.__cause__, (InventoryError, OSError, SessionStillExiting)):
            # A bot's native read failed inside the sweep or the reconciliation, which
            # wrap the failure: name it, as bot start, stop and restart do (#2487). A
            # stopped session still exiting is named too: its text is fixed words and a count.
            data["cause"] = failure_cause(exc.__cause__)
            message = f"{named}: {data['cause']}"
        elif drift_cause(exc.__cause__, data):
            # A drifted unit stopped a bot's binding inside the sweep or the
            # reconciliation, which wrap it: name every unit, as the bot doors do (#2954).
            message = f"{named}: {data['cause']}"
        if exc.stops_withdrawn:
            data["stops_withdrawn"] = list(exc.stops_withdrawn)
            message = f"{message}; the stop that was waiting is taken back for {', '.join(exc.stops_withdrawn)}"
        if action == "restart":
            message = restart_unrecorded(exc.__cause__, data, message)
        cancelled = getattr(exc, "cancelled", None)
        if cancelled is not None:
            data.update(_cancel_data(cancelled))
            if cancelled.lead_kept:
                message = f"{message}; {lead_line(cancelled)}"
        hint = (f"bot status {exc.bot} says what it waits for" if action == "stop" else
                f"look at what failed with bot status, then run {start} again: a bot that runs is left as it is"
                if action == "start" else
                "inspect the failed bot before resuming the remaining sweep") if exc.bot else None
        if "drift" in data:
            hint = exc.__cause__.way_out
        raise CommandFailure("unavailable" if exc.effect_attempted or exc.unavailable else "conflict",
                             message, data=data, release_id=exc.release_id,
                             retryable=exiting or busy or getattr(exc.__cause__, "held", True) is False,
                             hint=exiting_hint("the sweep") if exiting else
                             "retry after the running bot lifecycle operation finishes" if busy else hint) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid fleet root or selector", data=data) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected fleet release differs from this executable",
                             data=data) from exc
    except (ActivationError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", "selected fleet configuration or activation is incomplete",
                             data=data) from exc
    except (InventoryError, OSError) as exc:
        raise native_state_refusal("fleet", exc, data) from exc
