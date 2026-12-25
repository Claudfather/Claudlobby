"""Public `fleet pause` and `fleet resume` (#2065)."""

from ..command_result import CommandFailure, CommandOutput

_HOLDS = ("The check-in beat starts no new work until `fleet resume`. No bot is stopped: running "
          "work goes on, and alerts, the overdue digest and messages still come. Only a worker's "
          "report that could not be typed into the manager's box waits in `brief` until then.",
          "Other timers keep running: the health check, scheduled briefings, and the audit sweep where it is on.")
_RECORDING = {"queued": "The shared record is not available now; the event waits and is recorded later.",
              "degraded": "The shared record did not take the event."}


def _lines(command: str, result) -> tuple[str, ...]:
    from ..pause_record import pause_line

    pause = result.pause
    if pause is None:
        said = "not paused. Nothing changed."
    elif pause["state"] == "unreadable":
        said = "resumed. The pause record could not be read; it is removed."
    else:
        since = pause_line(pause).removeprefix("Paused ")
        if command == "fleet.resume":
            said = f"resumed. It was paused {since}"
        else:
            said = f"paused {since}" if result.changed else f"already paused {since}. Nothing changed."
    lines = [f"{result.fleet}: {said}"]
    if command == "fleet.pause" and result.changed:
        lines.extend(_HOLDS)
    if result.recording in _RECORDING:
        said = _RECORDING[result.recording]
        if command == "fleet.resume" and result.recording == "degraded":
            said = (said.removesuffix(".") + ", so the next check-in may wait for a change or "
                    "for the beat's quiet ceiling.")
        lines.append(said)
    return tuple(lines)


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..fleet_pause import pause_fleet, resume_fleet
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..pause_record import FleetPauseError, FleetPauseInputError
    from ..releases import ReleaseError

    if args.seed:
        raise CommandFailure("conflict", "pausing a fleet requires an active host")
    try:
        if args.public_command == "fleet.pause":
            result = pause_fleet(root=args.root, fleet=args.fleet, reason=args.reason)
        else:
            result = resume_fleet(root=args.root, fleet=args.fleet)
    except FleetPauseInputError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    except FleetPauseError as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid root or fleet selector") from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "pausing a fleet requires the selected release") from exc
    except (ActivationError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", "selected fleet scope is unavailable") from exc
    return CommandOutput(result.data(), release_id=result.release_id,
                         lines=_lines(args.public_command, result))
