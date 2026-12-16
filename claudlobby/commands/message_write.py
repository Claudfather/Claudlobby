"""Public communication mutations; recording and native effects stay in their owners."""

from __future__ import annotations

from pathlib import Path
import os
import re
import sqlite3
import stat

from ..command_result import CommandFailure, CommandOutput
from ..request_ids import canonical_request_id
from ..runtime_admission import bound_runtime_release as _bound_release


def send_to_lead(root, *, package, fleet, alias, request_id, text, check):
    """The setup finish's one message: a registered local human's goal to the fleet's lead, through the
    local send path, under the provenance ``{"carrier": "setup_finish"}``.

    ``check(ctx, route)`` runs inside runtime admission immediately before delivery and refuses by
    raising. The durable request is required; nothing here retries or registers.
    """
    from ..application_messages import deliver_bound_message
    from ..message_context import resolve_message_route
    from ..message_payload import MessageBody
    from ..operation_context import bind_task_context, resolve_operation_scope
    from ..runtime_admission import (RuntimeIdentity, mutation_admission, runtime_release_id,
                                     runtime_route_matches)

    body = MessageBody.from_input(text)
    selected, origin = resolve_operation_scope(root=root, fleet=fleet, package=package)
    if origin is not None or selected.paths.seed:
        raise CommandFailure("conflict", "this send requires a local operator")
    with mutation_admission(selected.paths.root, identity=RuntimeIdentity.current(),
                            expected_release=_bound_release(selected.paths.package, generated=False)) as release:
        ctx = bind_task_context(selected, operator_alias=alias)
        route = resolve_message_route(selected.fleet.manager, root=selected.paths.root, fleet=selected.fleet.name,
                                      package=selected.paths.package, caller_context=ctx)
        if not runtime_route_matches(release, route) or route.caller != ctx.caller:
            raise CommandFailure("release_mismatch", "message route differs from selected release",
                                 release_id=runtime_release_id(release))
        check(ctx, route)
        return deliver_bound_message(route, body=body, request_id=request_id, caller_context=ctx,
                                     require_durable_request=True, provenance={"carrier": "setup_finish"})


def _body(args):
    from ..message_payload import MessageBody, MessagePayloadError
    from ..plane.registries import cap_for

    if args.text is not None:
        value = args.text
    else:
        path = Path(args.file).expanduser()
        fd = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise CommandFailure("invalid_argument", "message file must be a regular file")
            with os.fdopen(fd, "rb") as stream:
                fd = None
                value = stream.read(cap_for("communication", "body") + 1)
        except OSError as exc:
            raise CommandFailure("invalid_argument", "message file is unavailable") from exc
        finally:
            if fd is not None:
                os.close(fd)
    try:
        return MessageBody.from_input(value)
    except MessagePayloadError as exc:
        raise CommandFailure("invalid_argument", "message body is empty, invalid or over the byte cap") from exc


def _answer_human(selected, origin, parent, body, *, request_id, current) -> CommandOutput:
    """A generated bot's answer to its human sender (#2068): recorded on the
    Plane, carried by nothing, read with `message wait --for reply`."""
    from ..message_context import resolve_human_reply_route
    from ..message_operations import record_reply_to_human
    from ..task_operations import TaskActor
    from ..runtime_admission import runtime_release_id, runtime_provenance, runtime_route_matches

    release_id = runtime_release_id(current)
    route = resolve_human_reply_route(TaskActor(parent.sender.uid, parent.sender.alias),
                                      root=selected.paths.root, fleet=selected.fleet.name,
                                      package=selected.paths.package)
    if not runtime_route_matches(current, route):
        raise CommandFailure("release_mismatch", "message route differs from selected release",
                             release_id=release_id)
    if (route.caller.alias != f"bot:{origin.fleet.name}/{origin.bot_id}"
            or route.caller.uid != parent.destination.uid):
        raise CommandFailure("conflict", "reply route differs from recorded parent participants",
                             release_id=release_id)
    outcome = record_reply_to_human(route, selected.paths.package, body, request_id=request_id,
                                    parent_message_id=parent.message_id)
    data = {"fleet": route.selected.fleet.name, "message_id": outcome.message_id,
            "sender": {"uid": route.caller.uid, "alias": route.caller.alias},
            "destination": {"uid": route.peer.uid, "alias": route.peer.alias},
            "recording": outcome.recording, "request_persisted": outcome.request_persisted,
            "transport": "not_requested", "delivery": "not_requested",
            "receipt_observation": None, "integrity_verdict": None,
            "replayed": outcome.replayed, "alert": None, "reply_to_message_id": parent.message_id,
            **runtime_provenance(current)}
    if outcome.recording != "committed":
        raise CommandFailure(
            "unavailable", f"message {outcome.message_id}: recording {outcome.recording}. A reply to a "
            "human has no carrier, so it exists only once it is recorded",
            data=data, release_id=release_id, retryable=True,
            hint=f"Retry the same request UUID {request_id}; a retry cannot duplicate the answer.")
    return CommandOutput(data, release_id=release_id,
                         lines=(f"{outcome.message_id}\trecording=committed\tdelivery=not_requested",))


#: ``message open``'s one request per team: a second opening (another text, a later start of the lead, a
#: recompose or an update, another person since) finds it recorded and is refused, so the lead greets once.
_OPENING_LABEL = "claudlobby:team-opening:"
#: The most ``message open --wait`` waits for the person's message grant, and how often it looks.
OPEN_WAIT_MAX = 540
_OPEN_POLL_S = 5.0


def opening_request_id(fleet_uid):
    """The opening's request id, derived from the team alone: one opening per team, ever."""
    from uuid import NAMESPACE_URL, uuid5
    return str(uuid5(NAMESPACE_URL, _OPENING_LABEL + fleet_uid))


def open_with_person(args, *, sleep=None, clock=None) -> CommandOutput:
    """``message open``: a team lead's one opening message to the person who holds its team's message
    grant, written by the lead, recorded on the Plane and carried by nothing (as a reply to a person is).

    Only the generated manager of its own fleet; the person is read by core, never named. ``--wait``
    waits up to ``OPEN_WAIT_MAX`` seconds for that person (a team start's finish grants them messages
    shortly after the team starts), else ``unavailable`` (``owner_not_ready``). Once per team, recorded
    by its request receipt: any second opening is ``conflict`` (``already_opened``); the same text to the
    same person again is its replay."""
    import time
    from ..message_context import MessageContextError, OwnerNotReady, resolve_owner_opening_route
    from ..message_operations import MessageConflict, MessageIdentityUnavailable, record_reply_to_human
    from ..operation_context import is_generated_caller
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError
    from ..runtime_admission import (RuntimeIdentity, mutation_admission, runtime_provenance,
                                     runtime_release_id, runtime_route_matches)
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    if args.seed or not is_generated_caller():
        raise CommandFailure("conflict", "only a team's lead opens with its person")
    wait = args.wait or 0
    if not 0 <= wait <= OPEN_WAIT_MAX:
        raise CommandFailure("invalid_argument", f"--wait is 0 to {OPEN_WAIT_MAX} seconds")
    body = _body(args)
    deadline, release_id = clock() + wait, None
    try:
        while True:
            from ..operation_context import resolve_operation_scope
            selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
            if selected.paths.seed or origin is None:
                raise CommandFailure("conflict", "only a team's lead opens with its person")
            try:
                with mutation_admission(selected.paths.root, identity=RuntimeIdentity.current(),
                                        expected_release=_bound_release(selected.paths.package, generated=True)) as release:
                    release_id = runtime_release_id(release)
                    route = resolve_owner_opening_route(root=selected.paths.root, fleet=selected.fleet.name,
                                                        package=selected.paths.package)
                    if not runtime_route_matches(release, route):
                        raise CommandFailure("release_mismatch", "message route differs from selected release",
                                             release_id=release_id)
                    request_id = opening_request_id(route.selected_fleet_uid)
                    outcome = record_reply_to_human(route, selected.paths.package, body,
                                                    request_id=request_id, parent_message_id=None)
                    current = release
                    break
            except OwnerNotReady:
                if clock() >= deadline:
                    raise CommandFailure("unavailable", "owner_not_ready: no person can message this team yet",
                                         data={"reason": "owner_not_ready"}, retryable=True,
                                         release_id=release_id) from None
                sleep(min(_OPEN_POLL_S, max(0.0, deadline - clock())))
    except CommandFailure:
        raise
    except ReceiptBusy as exc:
        raise CommandFailure("conflict", "another invocation holds the opening", retryable=True,
                             release_id=release_id) from exc
    except (ReceiptConflict, MessageConflict) as exc:
        raise CommandFailure("conflict", "already_opened: this team's lead already greeted its person",
                             data={"reason": "already_opened"}, release_id=release_id) from exc
    except ReceiptError as exc:
        raise CommandFailure("conflict", "message request receipt is invalid or unsafe",
                             release_id=release_id) from exc
    except MessageIdentityUnavailable as exc:
        raise CommandFailure("unavailable", "message identity is unavailable", retryable=True,
                             release_id=release_id) from exc
    except MessageContextError as exc:
        raise CommandFailure("conflict", "only a team's lead opens with its person",
                             release_id=release_id) from exc
    except Exception as exc:
        from ..activation_state import ActivationError
        from ..config_plan import PlanError
        from ..operation_context import OperationContextError
        from ..releases import ReleaseError
        if isinstance(exc, ReleaseError):
            raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                                 release_id=release_id) from exc
        if isinstance(exc, (OperationContextError, ActivationError, PlanError)):
            raise CommandFailure("conflict", "active message scope is invalid", release_id=release_id) from exc
        if isinstance(exc, (OSError, sqlite3.Error)):
            raise CommandFailure("unavailable", "message scope or storage is unavailable",
                                 release_id=release_id) from exc
        raise
    data = {"fleet": route.selected.fleet.name, "message_id": outcome.message_id, "request_id": request_id,
            "sender": {"uid": route.caller.uid, "alias": route.caller.alias},
            "destination": {"uid": route.peer.uid, "alias": route.peer.alias},
            "recording": outcome.recording, "request_persisted": outcome.request_persisted,
            "transport": "not_requested", "delivery": "not_requested", "replayed": outcome.replayed,
            **runtime_provenance(current)}
    if outcome.recording != "committed":
        raise CommandFailure(
            "unavailable", f"message {outcome.message_id}: recording {outcome.recording}. An opening has no "
            "carrier, so it exists only once it is recorded", data=data, release_id=release_id, retryable=True,
            hint="Run the same message open again with the same text; it cannot duplicate the opening.")
    return CommandOutput(data, release_id=release_id,
                         lines=(f"{outcome.message_id}\trecording=committed\tdelivery=not_requested",))


def deliver_bound_message(route, *, body=None, report=None, request_id,
                          kind="chat", parent_message_id=None,
                          retry_uncertain=False, caller_context=None,
                          require_durable_request=False, replay_only=False) -> CommandOutput:
    """CLI presentation over the shared admitted message workflow."""
    from ..application_messages import deliver_bound_message as deliver

    result = deliver(route, body=body, report=report, request_id=request_id,
                     kind=kind, parent_message_id=parent_message_id,
                     retry_uncertain=retry_uncertain, caller_context=caller_context,
                     require_durable_request=require_durable_request, replay_only=replay_only)
    data = result.data
    if data.get("delivery") == "held":
        # The recipient is restarting for an update; the update delivers this once when it is back.
        return CommandOutput(data, release_id=result.release_id,
                             lines=(f"{data['message_id']}\trecording={data['recording']}\tdelivery=held",
                                    f"{data['delivery_note']}. Do not resend it or escalate."))
    return CommandOutput(data, release_id=result.release_id,
                         lines=(f"{data['message_id']}\trecording={data['recording']}\t"
                                "delivery=received",))


def dispatch(args, *, expected_identity=None) -> CommandOutput:
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_context import MessageContextError, resolve_message_route
    from ..message_operations import MessageConflict, MessageIdentityUnavailable
    from ..message_queries import MessageQueryError, show_message
    from ..operation_context import (OperationContextError, OperationContextUnavailableError,
                                     bind_task_context, resolve_operation_scope,
                                     resolve_task_mutation_context)
    from ..paths import InvalidPathSelector
    from ..plane.contracts import ContractViolation
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    from ..report_payload import ReportPayload, ReportPayloadError
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError
    from ..runtime_admission import (RuntimeIdentity, mutation_admission,
                                     runtime_release_id, runtime_route_matches)

    if args.public_command == "message.open":
        return open_with_person(args)
    release_id = None
    try:
        if args.seed:
            raise CommandFailure("conflict", "seed configuration has no message mutations")
        from ..operation_context import is_generated_caller
        from . import operator_messages
        sending = args.public_command == "message.send"
        operator_send = sending and not is_generated_caller()
        request_id = (operator_messages.check_id(args) if operator_send else
                      canonical_request_id(args.request_id))
        is_report = args.public_command == "fleet.reports.submit"
        body = report = None
        if is_report:
            report = ReportPayload(args.status, summary=args.summary, percent=args.percent,
                                   pr_url=args.pr, pr_role=args.pr_role,
                                   artifacts=tuple(args.artifact), issues=tuple(args.issue), skill=args.skill)
        else:
            body = _body(args)
        selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
        if selected.paths.seed:
            raise CommandFailure("conflict", "seed configuration has no message mutations")
        if is_report and (origin is None or origin.bot_id is None):
            raise CommandFailure("conflict", "unlinked reports require a generated bot caller")
        if is_report and origin.fleet.name != selected.fleet.name:
            raise CommandFailure("conflict", "unlinked reports go to the caller's own fleet manager")
        if origin is not None and origin.bot_id is None:
            raise CommandFailure("release_mismatch", "generated caller lacks a bot identity")
        if origin is None and is_generated_caller():
            raise CommandFailure("conflict", "a timer cannot act as a human")
        if expected_identity is not None and not operator_send:
            raise CommandFailure("conflict", "remote message requires an operator")
        pointer = None
        replay_only = args.replay_only if expected_identity is not None else False
        if operator_send:
            from ..active_config import resolve_active_context
            from ..message_context import _parts
            fleet, bot = _parts(args.to, selected.fleet.name)
            peer = selected if fleet == selected.fleet.name else resolve_active_context(
                root=selected.paths.root, fleet=fleet, package=selected.paths.package)
            if bot not in peer.fleet.bots:
                raise CommandFailure("not_found", "bot is not in the published fleet",
                                     data={"transport": "not_attempted"})
        if operator_send and expected_identity is None:
            from ..operation_context import _local_operator_alias, _host_uid
            uid = _host_uid(selected.paths.root)
            pointer, replay_only = operator_messages.prepare(
                args, host="local", binding=uid, host_uid=uid, operator=_local_operator_alias(),
                fleet=selected.fleet.name, recipient=f"bot:{fleet}/{bot}",
                launcher=str(selected.paths.package.installation.cli))
            request_id = pointer.request_id
        bound_release = _bound_release(selected.paths.package, generated=origin is not None)
        with mutation_admission(selected.paths.root, identity=RuntimeIdentity.current(),
                                expected_release=bound_release) as release:
            release_id = runtime_release_id(release)
            if expected_identity is not None:
                from .operator_stdio import current_identity
                if current_identity(selected.paths.root) != expected_identity:
                    raise CommandFailure("conflict", "destination changed during admission")
            human_ctx = (resolve_task_mutation_context(root=selected.paths.root,
                         fleet=selected.fleet.name, package=selected.paths.package)
                         if origin is None else None)
            parent_message_id = None
            target = args.to if args.public_command == "message.send" else None
            if is_report:
                target = selected.fleet.manager
            if args.public_command == "message.reply":
                parent_message_id = args.message_id
                parent_ctx = (human_ctx if human_ctx is not None else
                              bind_task_context(selected, origin=origin))
                parent = show_message(parent_ctx, parent_message_id)
                addressed = (parent.destination is not None
                             and parent.destination.uid == parent_ctx.caller.uid
                             and parent.destination.alias == parent_ctx.caller.alias)
                if (addressed and origin is not None and parent.sender.fleet_uid is None
                        and parent.sender.alias.startswith("human:")):
                    return _answer_human(selected, origin, parent, body,
                                         request_id=request_id, current=release)
                if not addressed or not parent.sender.alias.startswith("bot:") or parent.sender.fleet_uid is None:
                    raise CommandFailure("conflict", "reply requires a recorded bot or human sender and this caller as recipient",
                                         release_id=release_id)
                target = parent.sender.alias.removeprefix("bot:")
            route = resolve_message_route(target, root=selected.paths.root,
                                          fleet=selected.fleet.name,
                                          package=selected.paths.package,
                                          caller_context=human_ctx)
            if (not runtime_route_matches(release, route)
                    or human_ctx is not None and route.caller != human_ctx.caller
                    or origin is not None and route.caller.alias !=
                    f"bot:{origin.fleet.name}/{origin.bot_id}"):
                raise CommandFailure("release_mismatch", "message route differs from selected release",
                                     release_id=release_id)
            if parent_message_id is not None and (
                    route.caller.uid != parent.destination.uid
                    or route.peer.uid != parent.sender.uid
                    or route.peer.alias != parent.sender.alias
                    or route.peer_fleet_uid != parent.sender.fleet_uid):
                raise CommandFailure("conflict", "reply route differs from recorded parent participants",
                                     release_id=release_id)
            if pointer and (route.host_uid, route.caller.alias, route.peer.alias) != (
                    pointer.host_uid, pointer.operator, pointer.recipient):
                raise CommandFailure("conflict", "message destination changed during admission")
            if expected_identity and (route.host_uid != expected_identity["host_uid"]
                                      or route.caller.alias != expected_identity["operator"]):
                raise CommandFailure("conflict", "operator binding differs from the message route")

            def deliver():
                return deliver_bound_message(
                    route, body=body, report=report, request_id=request_id,
                    kind=args.kind if sending else "chat", parent_message_id=parent_message_id,
                    retry_uncertain=args.retry_uncertain, caller_context=human_ctx,
                    require_durable_request=operator_send, replay_only=replay_only)

            return operator_messages.submit(pointer, deliver, replay_only=replay_only) if pointer else deliver()
    except CommandFailure:
        raise
    except ReportPayloadError as exc:
        # The payload's own reason names the field and the rule, never the value (#2935).
        raise CommandFailure("invalid_argument", f"invalid report fields: {exc}",
                             release_id=release_id) from exc
    except ReceiptBusy as exc:
        raise CommandFailure("conflict", "another invocation holds this request",
                             hint=f"Retry the same request UUID {request_id} after it exits.",
                             retryable=True, release_id=release_id) from exc
    except (ReceiptConflict, MessageConflict) as exc:
        raise CommandFailure("conflict", "message request conflicts with recorded history or another caller",
                             release_id=release_id) from exc
    except ReceiptError as exc:
        raise CommandFailure("conflict", "message request receipt is invalid or unsafe",
                             release_id=release_id) from exc
    except MessageQueryError as exc:
        raise CommandFailure(exc.code, "reply parent is not readable in this caller's scope",
                             release_id=release_id) from exc
    except ContractViolation as exc:
        raise CommandFailure("conflict", "message capture or Plane contract is invalid",
                             release_id=release_id) from exc
    except InvalidPathSelector as exc:
        raise CommandFailure("invalid_argument", "invalid message root or fleet selector",
                             release_id=release_id) from exc
    except OperationContextUnavailableError as exc:
        raise CommandFailure("unavailable", "message identity registry is unavailable",
                             retryable=True, release_id=release_id) from exc
    except MessageIdentityUnavailable as exc:
        raise CommandFailure("unavailable", "local human identity proof is unavailable",
                             retryable=True, release_id=release_id) from exc
    except (MessageContextError, OperationContextError, BotNotFoundError,
            ActivationError, PlanError) as exc:
        raise CommandFailure("conflict", "active message scope or destination is invalid",
                             release_id=release_id) from exc
    except ReleaseError as exc:
        raise CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                             release_id=release_id) from exc
    except (PendingMigrationError, DowngradeError, OSError, sqlite3.Error) as exc:
        raise CommandFailure("unavailable", "message scope or storage is unavailable",
                             release_id=release_id) from exc
