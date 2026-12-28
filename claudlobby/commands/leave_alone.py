"""Public `bot leave-alone` (#4075)."""

from ..command_result import CommandFailure, CommandOutput


def _lines(result) -> tuple[str, ...]:
    from .fleet_pause import _RECORDING

    who, note = f"{result.fleet}/{result.bot}", result.note
    if result.state == "set":
        lines = [f"{who}: {note.line(result.bot)}",
                 "Nothing restarts or stops it before then, but for a host update, a restart of the computer or a stop "
                 f"of the whole team on the website. To take the note away, run bot leave-alone {result.bot} --end."]
        if result.session_gone:
            lines.append("Its session is gone, and keepalive does not bring it back before then.")
    elif note is None:
        lines = [f"{who}: not left alone. Nothing changed."]
    elif note.by is None:
        lines = [f"{who}: no longer left alone. The note could not be read; it is removed."]
    else:
        lines = [f"{who}: no longer left alone. The note was set {note.since} by {note.by}: {note.reason}"]
    if result.recording in _RECORDING:
        lines.append(_RECORDING[result.recording])
    return tuple(lines)


def dispatch(args) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..bot_leave_alone import end_leave_alone, leave_bot_alone
    from ..bot_operations import BotLifecycleError
    from ..config_plan import PlanError
    from ..context import resolve_paths
    from ..leave_alone import DEFAULT, LeaveAloneError, LeaveAloneInputError
    from ..operation_context import OperationContextError
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError

    if args.seed:
        raise CommandFailure("conflict", "bot lifecycle requires an active host, not seed configuration")
    if (args.reason is None) is not args.end or args.end and args.time is not None:
        raise CommandFailure("invalid_argument", "--reason is needed to set a note; --end takes one away")
    try:
        root = resolve_paths(root=args.root).root
        if args.end:
            result = end_leave_alone(root=root, fleet=args.fleet, bot=args.bot_id)
        else:
            result = leave_bot_alone(root=root, fleet=args.fleet, bot=args.bot_id, reason=args.reason,
                                     time=args.time or DEFAULT)
    except LeaveAloneInputError as exc:
        raise CommandFailure("invalid_argument", str(exc)) from exc
    except LeaveAloneError as exc:
        raise CommandFailure("conflict", str(exc)) from exc
    except BotLifecycleError as exc:
        raise CommandFailure("conflict", str(exc), retryable=exc.busy,
                             hint="retry after the running bot lifecycle operation finishes" if exc.busy
                             else None) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid bot root or fleet selector") from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected bot release differs from this executable") from exc
    except (ActivationError, PlanError, OperationContextError) as exc:
        raise CommandFailure("conflict", "selected bot configuration or activation is incomplete") from exc
    return CommandOutput(result.data(), release_id=result.release_id, lines=_lines(result))
