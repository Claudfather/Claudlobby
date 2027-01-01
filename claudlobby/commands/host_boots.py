"""`host boots` and the hidden `_host-boot-tick`: each start of the computer on record (#1644, #995)."""

from ..command_result import CommandFailure, CommandOutput


def tick(args) -> int:
    """Put this start on record when it is not there yet (the hourly host health check runs it)."""
    from ..command_result import execute
    return execute("host.boot-tick", lambda: _record(args), json_output=False)


def _record(args) -> CommandOutput:
    from ..context import resolve_paths
    from ..host_boot_record import record_on_plane, this_computer, tick as once

    root = resolve_paths(root=args.root).root
    said = once(root, this_computer(), record=record_on_plane(root))
    return CommandOutput({"boot_record": said}, lines=(said,))


def dispatch(args) -> CommandOutput:
    from ..context import resolve_paths
    from ..host_boot_record import BootRecordError, boot_lines, read_boots
    from ..paths import InvalidPathSelector

    if args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "the starts of a computer belong to no team: "
                                                 "leave --fleet and --seed out")
    try:
        boots = read_boots(resolve_paths(root=args.root).root)
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid root selector") from exc
    except BootRecordError as exc:
        raise CommandFailure("unavailable", str(exc)) from exc
    return CommandOutput({"boots": boots, "since": boots[-1]["started_at"] if boots else None},
                         lines=tuple(boot_lines(boots)))
