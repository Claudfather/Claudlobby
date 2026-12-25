"""Public `host usage-reading record` and `show` (#2461)."""

from datetime import datetime, timezone

from ..command_result import CommandFailure, CommandOutput

_RECORDING = {
    "committed": "The full brief of every manager on this computer shows it, with its age.",
    "queued": "The shared record is not available now. The reading waits in its queue, and managers see it once the "
              "queue is taken in."}


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..context import resolve_paths
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError
    from ..usage_reading import (UsageReadingError, UsageReadingInputError, read_usage_readings, reading_line,
                                 record_usage_reading)

    if args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "a usage reading belongs to this computer and to no team: "
                                                 "leave --fleet and --seed out")
    now = datetime.now(timezone.utc)
    try:
        root = resolve_paths(root=args.root).root
        if args.public_command == "host.usage-reading.show":
            readings = read_usage_readings(root, now)
            return CommandOutput({"usage_readings": readings}, lines=tuple(map(reading_line, readings)) or (
                "The shared record has no weekly-limit reading of the last 14 days. "
                "One that still waits in its queue does not count.",))
        result = record_usage_reading(root, now, used=args.used, source=args.source, read_at=args.read_at,
                                      resets_at=args.resets_at, login=args.login)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid root selector") from exc
    except UsageReadingInputError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    except UsageReadingError as exc:
        raise CommandFailure(exc.code, str(exc)) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "writing down a usage reading requires the selected release") from exc
    except ActivationError as exc:
        raise CommandFailure("conflict", "writing down a usage reading requires an active host") from exc
    lines = [f"Written down: {reading_line(result['reading'])}"]
    if result["replaces"]:
        lines.append(f"It replaces: {reading_line(result['replaces'])}")
    return CommandOutput(result, lines=(*lines, _RECORDING[result["recording"]]))
