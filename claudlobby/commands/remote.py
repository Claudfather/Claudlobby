"""The finite set of public routes that accept a remote operator destination."""

from ..command_result import CommandFailure


def dispatch(args):
    command = getattr(args, "public_command", None)
    if command not in {"fleet.list", "bot.list"} or args.seed:
        raise CommandFailure("invalid_argument", "this command or seed cannot use a remote host")
    from ..operator_protocol import require_operator
    require_operator()
    if getattr(args, "repeated_root", False):
        raise CommandFailure("invalid_argument", "specify --root once for a remote operation")
    if args.root is not None:
        from ..context import resolve_paths
        try:
            resolve_paths(root=args.root)
        except (ValueError, OSError) as exc:
            raise CommandFailure("invalid_argument", "invalid local data root") from exc

    from ..remote_operator import remote_operation
    from .directory_read import render
    params = {"fleet": args.fleet}
    if command == "bot.list":
        params["running"] = args.running
    return render(command, remote_operation(args.operator_host, command, params))
