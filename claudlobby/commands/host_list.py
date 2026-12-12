"""List known machines offline. Generated callers see published names alone."""

import os

from ..command_result import CommandFailure, CommandOutput
from ..host_directory import HostDirectoryError, load_hosts, visible_hosts


def dispatch(args) -> CommandOutput:
    if args.seed:
        raise CommandFailure("invalid_argument", "host list does not accept --seed")
    from ..operation_context import is_generated_caller

    generated = is_generated_caller()
    if generated and not os.environ.get("CLAUDLOBBY_ROOT", "").strip():
        raise CommandFailure("conflict", "generated host list requires its own root")
    references = None
    if generated or args.fleet is not None:
        from ..directory import published_directory
        selected = published_directory(args.root, args.fleet)
        references = selected.contexts[0].fleet.external_hosts
        selected.check()
    try:
        directory = None if generated else load_hosts()
    except HostDirectoryError as exc:
        raise CommandFailure("conflict", str(exc), hint="check ~/.config/claudlobby/hosts.yaml") from exc

    items = visible_hosts(directory, references)
    width = max(len(item["host"]) for item in items)
    lines = [f"{'HOST':<{width}}  CONNECTION"]
    lines.extend(f"{item['host']:<{width}}  {item['connection']}" for item in items)
    return CommandOutput({"items": items}, lines=tuple(lines))
