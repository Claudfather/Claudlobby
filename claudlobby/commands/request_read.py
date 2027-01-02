"""Public read-only view of one retained request and its independent fact proof."""

from __future__ import annotations

from dataclasses import asdict, replace

from ..command_result import CommandFailure, CommandOutput
from ..reference_hints import note_prefix, uuid_shape


def message_line(message: dict) -> str:
    """Format verified fields in the same order for both request views."""
    return ("{sender} -> {recipient}  recording={recording}  proof={recording_proof}  transport={transport}  "
            "receipt={receipt_observation}  integrity={integrity_verdict}".format(**message))


def _lines(view) -> tuple[str, ...]:
    lines = [f"{view.request_id}\t{view.operation}/v{view.operation_version}\t"
             f"observed_attempt={view.observed_attempt}"]
    for index, stage in enumerate(view.stages, 1):
        proof = stage.proof.status if stage.proof is not None else "not_applicable"
        lines.append(f"stage {index} {stage.kind}\trecorded={stage.recorded_status}\t"
                     f"recording_proof={proof}")
    for attempt in view.transmissions:
        transport = attempt.transport.status if attempt.transport is not None else "unobserved"
        proof = attempt.proof.status if attempt.proof is not None else "not_available"
        reason = attempt.transport.reason if attempt.transport is not None else None
        lines.append(f"transmission {attempt.attempt_no}\ttransport={transport}\t"
                     f"recorded={attempt.recorded_status}\trecording_proof={proof}"
                     + (f"\treason={reason}" if reason else ""))
    for row in view.recipients or ():
        lines.append(f"{row.to}\trequest={row.request_id}\tdelivery={row.delivery}"
                     + (f"\treason={row.transport_reason}" if row.transport_reason else ""))
    if view.provenance is not None:
        lines.append("provenance\t" + "\t".join(f"{key}={view.provenance[key]}"
                                                 for key in ("carrier", "account", "binding_revision")
                                                 if key in view.provenance))
    return tuple(lines)


def _record(view) -> dict:
    """The record as its reader gets it: a bot's names the recipient, not the way to its window."""
    from ..operation_context import is_generated_caller

    record = asdict(view)
    if record["recipients"] is None:
        del record["recipients"]
    if is_generated_caller():
        for part, name in (("route", "peer_destination"), ("route", "manager_destination"), ("provenance", "account")):
            (record[part] or {}).pop(name, None)
    return record


def _operator_message(destination, view, identity, recipient, stamp):
    """An OS actor can inspect their own sends without creating an identity."""
    from ..message_context import MessageContextError, resolve_message_route
    from ..message_observation import MessageScopeMismatch, observe_message
    from ..message_queries import MessageQueryError
    from ..operation_context import (OperationContextError, _local_operator_alias,
                                     bind_task_context, is_generated_caller)
    from ..request_receipts import same_native_route

    try:
        if view.operation != "message.send" or view.route is None or is_generated_caller():
            raise MessageScopeMismatch
        alias = _local_operator_alias()
        peer = view.route.recipient_alias
        if (view.route.caller_alias != alias or recipient is not None and recipient != peer
                or identity is not None and (identity["host_uid"] != view.host_uid
                                             or identity["operator"] != alias
                                             or view.route.peer_fleet_uid != view.fleet_uid)):
            raise MessageScopeMismatch
        from ..operation_context import OperationContextUnavailableError, _host_uid
        try:
            ctx = bind_task_context(destination, operator_alias=alias)
        except OperationContextUnavailableError:
            # No registry means no current actor UID proof. Only project the
            # retained facts after checking the OS alias and published targets.
            from ..message_context import matches_retained_operator_route
            from ..message_observation import MessageObservation, unavailable_proof
            if (_host_uid(destination.paths.root) != view.host_uid
                    or not matches_retained_operator_route(destination, stamp, view)):
                raise MessageScopeMismatch
            proof = unavailable_proof(destination.paths.root, view)
            return MessageObservation(view, proof).summary(destination.fleet.name)
        route = resolve_message_route(peer.removeprefix("bot:"), root=ctx.root,
                                      fleet=destination.fleet.name, package=destination.paths.package,
                                      caller_context=ctx)
        if not same_native_route(view.route, route.receipt_binding(), view.operation):
            raise MessageScopeMismatch
        return observe_message(ctx, view, route.peer, route.peer_fleet_uid).summary(destination.fleet.name)
    except (MessageScopeMismatch, MessageContextError, MessageQueryError, OperationContextError) as exc:
        # The existing local request view remains readable for other operations,
        # historical actors and unavailable Plane identity records.
        if identity is None:
            return None
        if isinstance(exc, OperationContextError):
            raise
        raise CommandFailure("conflict", "request differs from the bound operator or route") from exc


def remote_show(root, fleet, request_id, identity, recipient=None):
    """Only the verified message projection can cross the operator channel."""
    from ..request_ids import canonical_request_id

    if not fleet or not identity:
        raise CommandFailure("invalid_argument", "remote request lookup requires a fleet and identity")
    return _read(root, fleet, canonical_request_id(request_id), identity=identity, recipient=recipient)


def dispatch(args) -> CommandOutput:
    if args.seed:
        raise CommandFailure("conflict", "seed configuration has no retained request history")
    from ..operation_context import is_generated_caller
    return _read(args.root, args.fleet, args.request_id,
                 local_recovery=getattr(args, "operator_host", None) == "local" and not is_generated_caller())


def _read(root, fleet, request_id, *, identity=None, recipient=None, local_recovery=False):
    from ..activation_identity import read_current_identity_bindings
    from ..activation_state import ActivationError
    from ..active_config import runtime_read_stamp
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..operation_context import (OperationContextError, OperationContextUnavailableError,
                                     resolve_operation_scope)
    from ..paths import InvalidPathSelector
    from ..releases import ReleaseError
    from ..request_queries import RequestQueryError, read_request
    from ..waiting_messages import UNTIL, standing

    release_id = None
    try:
        destination, _origin = resolve_operation_scope(root=root, fleet=fleet)
        if destination.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no retained request history")
        selected = runtime_read_stamp(destination.paths.root, package=destination.paths.package)
        if selected is None:
            raise CommandFailure("conflict", "active request selection is unavailable")
        release_id = selected.release_id
        bindings = read_current_identity_bindings(destination.paths.root, destination.fleet.name,
                                                   package=destination.paths.package)
        if (bindings["manager"] != destination.fleet.manager
                or set(bindings["bots"]) != set(destination.fleet.bots)):
            raise CommandFailure("conflict", "active request identity bindings differ from frozen fleet",
                                 release_id=release_id)
        if local_recovery:
            from ..pending_requests import check_local_identity
            check_local_identity(destination.paths.package.installation.cli, bindings["host_uid"],
                                 destination.fleet.name, request_id)
        pointer = None
        if identity is None and _origin is None and uuid_shape(request_id) == "canonical":
            from ..operation_context import is_generated_caller
            from ..pending_requests import lookup
            if not is_generated_caller():
                try:
                    pointer = lookup("local", bindings["host_uid"], destination.fleet.name, request_id)
                except (CommandFailure, OSError):
                    if local_recovery:
                        raise
                    # Ordinary historical reads do not depend on account-local pointers.
        view = read_request(destination.paths.root, bindings["fleet_uid"], request_id, prefix=identity is None)
        if view.host_uid != bindings["host_uid"] or view.fleet_uid != bindings["fleet_uid"]:
            raise CommandFailure("conflict", "retained request belongs to another active host or fleet",
                                 release_id=release_id)
        message = _operator_message(destination, view, identity, recipient, selected)
        selected.check(destination.paths.root, package=destination.paths.package,
                       message="active request selection changed during read")
        if identity is not None:
            return message
        record = _record(view)
        data = {"fleet": destination.fleet.name, "request": record, **selected.provenance}
        lines = note_prefix(data, _lines(replace(view, provenance=record["provenance"])), request_id,
                            view.request_id)
        waits = standing(destination.paths.root, view.message_id) if view.message_id else None
        if waits is not None:
            data["waiting"] = waits
            lines += (f"waits until {UNTIL[waits['held_for']].format('its recipient')}, at the latest until "
                      f"{waits['held_until']}, with {waits['waiting_before']} before it",)
        if message is not None:
            data["message"] = message
            # Native paths from the frozen route stay private.
            data["request"].pop("route", None)
            lines += (message_line(message),)
            if (message["confirmed"] and pointer and pointer.operator == message["sender"]
                    and pointer.recipient == message["recipient"]):
                from ..pending_requests import complete
                return CommandOutput(data, release_id=release_id, lines=lines,
                                     after_flush=lambda: complete(pointer))
        return CommandOutput(data, release_id=release_id, lines=lines)
    except CommandFailure:
        raise
    except RequestQueryError as exc:
        raise CommandFailure(exc.code, str(exc), hint=getattr(exc, "hint", None),
                             retryable=exc.code == "unavailable", release_id=release_id) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "request scope is unavailable",
                             retryable=True, release_id=release_id) from exc
    except OperationContextError as exc:
        raise CommandFailure("conflict", "generated request caller conflicts with active scope",
                             release_id=release_id) from exc
    except BotNotFoundError as exc:
        raise CommandFailure("conflict", "generated bot origin is not in the active fleet",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid request root or fleet selector",
                             release_id=release_id) from exc
    except ActivationError as exc:
        message = str(exc)
        if "executing package differ" in message or "selected release differ" in message:
            raise CommandFailure("release_mismatch", "selected release differs from this CLI",
                                 release_id=release_id) from exc
        if "unavailable" in message:
            raise CommandFailure("unavailable", "active request scope is unavailable",
                                 retryable=True, release_id=release_id) from exc
        raise CommandFailure("conflict", "active request scope or identity binding is incomplete",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                             release_id=release_id) from exc
    except PlanError as exc:
        raise CommandFailure("conflict", "active request configuration is incomplete",
                             release_id=release_id) from exc
    except (OSError, ValueError) as exc:
        raise CommandFailure("unavailable", "retained request scope cannot be read",
                             retryable=True, release_id=release_id) from exc
