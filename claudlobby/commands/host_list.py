"""List known machines offline. Generated callers see published names alone."""

import os

from ..command_result import CommandFailure, CommandOutput
from ..host_directory import HostDirectoryError, load_hosts, visible_hosts


def _references(args):
    from ..operation_context import resolve_operation_scope

    # A service or timer marker alone cannot establish an origin.
    if (("BOT_SERVICE" in os.environ and not {"BOT_ID", "BOT_NAME"}.intersection(os.environ))
            or ("CLAUDLOBBY_TIMER_CONTEXT" in os.environ and "FLEET_ROOT" not in os.environ)):
        raise CommandFailure("conflict", "incomplete generated caller context")
    try:
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
    except (ValueError, OSError, RuntimeError) as exc:
        raise CommandFailure("conflict", "cannot resolve the selected published fleet",
                             hint="check the active configuration and caller scope") from exc
    # The scope owner checks timer paths. Bot operations may have a different
    # destination, but reading host references stays in the caller's fleet.
    if origin is not None and (origin.paths.root != selected.paths.root
                               or origin.fleet.name != selected.fleet.name):
        raise CommandFailure("conflict", "host list requires the caller's own fleet")
    return selected.fleet.external_hosts


def dispatch(args) -> CommandOutput:
    if args.seed:
        raise CommandFailure("invalid_argument", "host list does not accept --seed")
    generated = any(key in os.environ for key in (
        "BOT_ID", "BOT_NAME", "BOT_DIR", "BOT_SERVICE", "FLEET_ROOT", "CLAUDLOBBY_TIMER_CONTEXT"))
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
