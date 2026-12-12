"""The finite set of public routes that accept a remote operator destination."""

from ..command_result import CommandFailure


def dispatch(args):
    command = getattr(args, "public_command", None)
    if command not in {"fleet.list", "bot.list", "message.send", "request.show"} or args.seed:
        raise CommandFailure("invalid_argument", "this command or seed cannot use a remote host")
    from ..operation_context import is_generated_caller
    if is_generated_caller():
        raise CommandFailure("conflict", "remote operations require a direct operator")
    if args.root is not None:
        from ..context import resolve_paths
        try:
            resolve_paths(root=args.root)
        except (ValueError, OSError) as exc:
            raise CommandFailure("invalid_argument", "invalid local data root") from exc

    if command in {"message.send", "request.show"}:
        from .operator_messages import remote
        return remote(args)
    from ..remote_operator import remote_operation
    from .directory_read import render
    params = {"fleet": args.fleet}
    if command == "bot.list":
        params["running"] = args.running
    return render(command, remote_operation(args.operator_host, command, params))
