"""Hidden `_waiting-messages-tick`: the every-minute job's look for one team (#3578)."""

from ..command_result import CommandFailure, CommandOutput


def tick(args) -> int:
    """Deliver the messages that wait for a bot of this team once it is free (keepalive-all.sh starts it)."""
    from ..command_result import execute
    return execute("message.waiting", lambda: _watch(args), json_output=False)


def _watch(args) -> CommandOutput:
    from functools import partial

    from ..activation_state import ActivationError
    from ..application_waiting import watch
    from ..operation_context import OperationContextError, resolve_operation_scope
    from ..runtime_admission import RuntimeIdentity, bound_runtime_release, mutation_admission

    try:
        selected, _origin = resolve_operation_scope(root=args.root, fleet=args.tick_fleet)
        expected = bound_runtime_release(selected.paths.package, generated=True)
        said = watch(selected, partial(mutation_admission, selected.paths.root, identity=RuntimeIdentity.current(),
                                       expected_release=expected))
    except (ActivationError, OperationContextError) as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    return CommandOutput({"messages": said}, lines=tuple(f"waiting-messages: {line}" for line in said)
                         or ("waiting-messages: none went in",))
