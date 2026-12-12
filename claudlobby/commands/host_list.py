"""List known machines offline. Generated callers see published names alone."""

from ..operation_context import directory_context, is_generated_caller

from ..command_result import CommandFailure, CommandOutput
from ..host_directory import HostDirectoryError, load_hosts, visible_hosts


def _references(args):
    try:
        selected = directory_context(root=args.root, fleet=args.fleet)
    except (ValueError, OSError, RuntimeError) as exc:
        raise CommandFailure("conflict", "cannot resolve the selected published fleet",
                             hint="check the active configuration and caller scope") from exc
    return selected.fleet.external_hosts


def dispatch(args) -> CommandOutput:
    if args.seed:
        raise CommandFailure("invalid_argument", "host list does not accept --seed")
    generated = is_generated_caller()
    references = _references(args) if generated or args.fleet is not None else None
    try:
        directory = None if generated else load_hosts()
    except HostDirectoryError as exc:
        raise CommandFailure("conflict", str(exc), hint="check ~/.config/claudlobby/hosts.yaml") from exc

    items = visible_hosts(directory, references)
    width = max(len(item["host"]) for item in items)
    lines = [f"{'HOST':<{width}}  CONNECTION"]
    lines.extend(f"{item['host']:<{width}}  {item['connection']}" for item in items)
    return CommandOutput({"items": items}, lines=tuple(lines))
