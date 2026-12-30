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
        raise CommandFailure("invalid_argument", str(exc)) from exc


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


#: The most ``message open --wait`` waits for the person's message grant, and how often it looks.
OPEN_WAIT_MAX = 540
_OPEN_POLL_S = 5.0
#: The longest opening, in code points: a short greeting and one question, never a carrier for a file.
OPENING_MAX = 500


def _opening_body(text):
    """The opening's text: one paragraph of at most ``OPENING_MAX`` code points, under the team goal's
    character rules (no control, line or paragraph separator, format, private-use or unassigned
    character, the zero-width joiner aside), or the rules of the names a person gives, which it may
    repeat (``shown_text.py``). ``invalid_argument`` (``opening_format``) otherwise."""
    from ..message_payload import MessageBody, MessagePayloadError
    from ..plane.team_start import _one_paragraph
    from ..shown_text import has_hidden
    from .setup import one_paragraph_goal
    if (not isinstance(text, str) or len(text) > OPENING_MAX
            or not _one_paragraph(text) and (not one_paragraph_goal(text) or has_hidden(text))):
        why = (f"it is {len(text)} characters, more than {OPENING_MAX}" if isinstance(text, str)
               and len(text) > OPENING_MAX else "it is empty, starts or ends with a space, or holds a line break or "
               "a control or formatting character")
        raise CommandFailure("invalid_argument", f"opening_format: {why}. Write one line of 1 to {OPENING_MAX} "
                             "characters with no line breaks, and run message open once more",
                             data={"reason": "opening_format"})
    try:
        return MessageBody.from_input(text)
    except MessagePayloadError as exc:
        raise CommandFailure("invalid_argument", "invalid message body",
                             data={"reason": "opening_format"}) from exc


def open_with_person(args, *, sleep=None, clock=None) -> CommandOutput:
    """``message open``: a team lead's one opening message to the person who holds its team's message
    grant, written by the lead, recorded on the Plane and carried by nothing (as a reply to a person is).

    Text only (``--text``, ``_opening_body``): there is no ``--file``. Only the generated manager of its
    own fleet, from its own runtime, and only for a team started from the workspace with no goal
    (``resolve_owner_opening_route``); the person is read by core, never named. ``--wait`` waits up to
    ``OPEN_WAIT_MAX`` seconds for the start's finish to let that person message the team, else
    ``unavailable`` (``owner_not_ready``). Once per team: the opening is recorded beside the team's start
    in the owner's records and under the team's one request id, so any second opening is ``conflict``
    (``already_opened``), even with its receipt gone. A refusal of another kind is ``conflict`` with
    its own reason (``not_a_goalless_start``, ``opening_refused``)."""
    import time
    from ..message_context import (AlreadyOpened, MessageContextError, NotGoallessStart, OwnerNotReady,
                                   resolve_owner_opening_route)
    from ..message_operations import MessageConflict, MessageIdentityUnavailable, record_reply_to_human
    from ..operation_context import is_generated_caller, resolve_operation_scope
    from ..plane import team_start
    from ..plane.owner_access import AccessDenied, AccessUnavailable, OwnerAccess
    from ..request_receipts import ReceiptBusy, ReceiptConflict, ReceiptError, opening_request_id
    from ..runtime_admission import (RuntimeIdentity, mutation_admission, runtime_provenance,
                                     runtime_release_id, runtime_route_matches)
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    if args.seed or not is_generated_caller():
        raise CommandFailure("conflict", "only a team's lead opens with its person")
    wait = args.wait or 0
    if not 0 <= wait <= OPEN_WAIT_MAX:
        raise CommandFailure("invalid_argument", f"--wait is 0 to {OPEN_WAIT_MAX} seconds")
    body = _opening_body(args.text)
    deadline, release_id = clock() + wait, None
    already = CommandFailure("conflict", "already_opened: this team's lead already greeted its person",
                             data={"reason": "already_opened"})
    try:
        while True:
            selected, origin = resolve_operation_scope(root=args.root, fleet=args.fleet)
            if selected.paths.seed or origin is None:
                raise CommandFailure("conflict", "only a team's lead opens with its person")
            try:
                with mutation_admission(selected.paths.root, identity=RuntimeIdentity.current(),
                                        expected_release=_bound_release(selected.paths.package, generated=True)) as release:
                    release_id = runtime_release_id(release)
                    route, opening = resolve_owner_opening_route(root=selected.paths.root, fleet=selected.fleet.name,
                                                                 package=selected.paths.package)
                    if not runtime_route_matches(release, route):
                        raise CommandFailure("release_mismatch", "message route differs from selected release",
                                             release_id=release_id)
                    request_id = opening_request_id(route.selected_fleet_uid)
                    outcome = record_reply_to_human(route, selected.paths.package, body,
                                                    request_id=request_id, parent_message_id=None)
                    if outcome.recording == "committed":
                        # Beside the team's start: a second opening is refused even with its receipt gone.
                        team_start.record_opening(OwnerAccess(selected.paths.root), opening.start_request_id,
                                                  {"request_id": request_id, "message_id": outcome.message_id})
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
    except AlreadyOpened as exc:
        raise already from exc
    except NotGoallessStart as exc:
        raise CommandFailure("conflict", f"not_a_goalless_start: {exc}", data={"reason": "not_a_goalless_start"},
                             release_id=release_id) from exc
    except ReceiptBusy as exc:
        raise CommandFailure("conflict", "another invocation holds the opening", retryable=True,
                             release_id=release_id) from exc
    except ReceiptConflict as exc:  # the team's one request id already holds another opening
        raise already from exc
    except AccessDenied as exc:
        if exc.code == "already_opened":
            raise already from exc
        raise CommandFailure("conflict", "the opening could not be recorded beside the team's start",
                             data={"reason": "opening_refused"}, release_id=release_id) from exc
    except AccessUnavailable as exc:
        raise CommandFailure("unavailable", "the opening is recorded, but not yet beside the team's start",
                             retryable=True, release_id=release_id,
                             hint="Run the same message open again with the same text.") from exc
    except MessageConflict as exc:  # the host or route under the opening differs: not an earlier opening
        raise CommandFailure("conflict", f"opening_refused: {exc}", data={"reason": "opening_refused"},
                             release_id=release_id) from exc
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
        failure = scope_failure(exc, release_id)
        if failure is None:
            raise
        raise failure from exc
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
    return _answer(result)


def _answer(result) -> CommandOutput:
    data = result.data
    if data.get("delivery") == "held":
        # Its recipient is restarting for an update, or is not free (--when-idle). The framework delivers this once.
        more = "" if data.get("held_for") == "idle" else " Do not resend it or escalate."
        return CommandOutput(data, release_id=result.release_id,
                             lines=(f"{data['message_id']}\trecording={data['recording']}\tdelivery=held",
                                    f"{data['delivery_note']}.{more}"))
    return CommandOutput(data, release_id=result.release_id,
                         lines=(f"{data['message_id']}\trecording={data['recording']}\t"
                                "delivery=received",))


def _minutes(args) -> int | None:
    """How long the message may wait for a free recipient, or None for a send that goes in now."""
    from ..task_defaults import WHEN_IDLE_MOST_MINUTES
    minutes = getattr(args, "when_idle", None)
    if minutes is None:
        return None
    if not 1 <= minutes <= WHEN_IDLE_MOST_MINUTES:
        raise CommandFailure("invalid_argument", f"--when-idle is a number of minutes from 1 to {WHEN_IDLE_MOST_MINUTES}")
    if args.retry_uncertain:
        raise CommandFailure("invalid_argument", "--when-idle and --retry-uncertain do not go together: the same command "
                                                 "without --retry-uncertain says how the message stands")
    return minutes


def _send_to_each(args, body, request_id, minutes, *, selected, origin, release) -> CommandOutput:
    """One message to several bots of one team (#1636). Every name and route is checked before the first send."""
    from .. import message_several
    from ..application_messages import deliver_bound_message as deliver_one
    from ..application_waiting import send_when_free
    from ..message_context import MessageContextError, resolve_message_route
    from ..runtime_admission import runtime_release_id, runtime_route_matches

    team, bots = message_several.one_team((args.to, *args.more_to), own=origin.fleet.name, selected=selected.fleet.name)
    routes = []
    for bot in bots:
        try:
            route = resolve_message_route(f"{team}/{bot}", root=selected.paths.root, fleet=selected.fleet.name,
                                          package=selected.paths.package)
        except MessageContextError as exc:
            raise CommandFailure("conflict", f"{exc}. Nothing was sent", release_id=runtime_release_id(release)) from exc
        if (not runtime_route_matches(release, route)
                or route.caller.alias != f"bot:{origin.fleet.name}/{origin.bot_id}"):
            raise CommandFailure("release_mismatch", "message route differs from selected release",
                                 release_id=runtime_release_id(release))
        routes.append(route)

    def deliver(route, own, retry):
        if minutes is not None:
            return send_when_free(route, body=body, request_id=own, kind=args.kind, minutes=minutes).data
        return deliver_one(route, body=body, request_id=own, kind=args.kind, retry_uncertain=retry,
                           require_durable_request=True).data

    return message_several.send_to_each(routes, body=body, kind=args.kind, request_id=request_id,
                                        retry_uncertain=args.retry_uncertain, waits=minutes is not None,
                                        deliver=deliver)


def scope_failure(exc, release_id):
    """The ``CommandFailure`` for an error of the message scope, route or storage, or ``None`` for any other."""
    from ..activation_state import ActivationError
    from ..config_plan import PlanError
    from ..context import BotNotFoundError
    from ..message_context import MessageContextError
    from ..operation_context import OperationContextError, OperationContextUnavailableError
    from ..paths import InvalidPathSelector
    from ..plane.contracts import ContractViolation
    from ..plane.migrations import DowngradeError
    from ..plane.schema_state import PendingMigrationError
    from ..releases import ReleaseError
    if isinstance(exc, ContractViolation):
        return CommandFailure("conflict", "message capture or Plane contract is invalid", release_id=release_id)
    if isinstance(exc, InvalidPathSelector):
        return CommandFailure("invalid_argument", "invalid message root or fleet selector", release_id=release_id)
    if isinstance(exc, OperationContextUnavailableError):
        return CommandFailure("unavailable", "message identity registry is unavailable",
                              retryable=True, release_id=release_id)
    if isinstance(exc, (MessageContextError, OperationContextError, BotNotFoundError, ActivationError, PlanError)):
        return CommandFailure("conflict", "active message scope or destination is invalid", release_id=release_id)
    if isinstance(exc, ReleaseError):
        return CommandFailure("release_mismatch", "selected release is unavailable or mismatched",
                              release_id=release_id)
    if isinstance(exc, (PendingMigrationError, DowngradeError, OSError, sqlite3.Error)):
        return CommandFailure("unavailable", "message scope or storage is unavailable", release_id=release_id)
    return None


def dispatch(args, *, expected_identity=None) -> CommandOutput:
    from ..message_context import resolve_message_route
    from ..message_operations import MessageConflict, MessageIdentityUnavailable
    from ..message_queries import MessageQueryError, show_message
    from ..operation_context import (bind_task_context, resolve_operation_scope,
                                     resolve_task_mutation_context)
    from ..report_payload import ReportPayload, ReportPayloadError, one_pull_request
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
        minutes = _minutes(args)
        if not is_generated_caller():
            operator_messages.bots_only(args)
        derived = args.public_command == "message.reply" and args.request_id is None
        request_id = (operator_messages.check_id(args) if operator_send else
                      None if derived else canonical_request_id(args.request_id))
        is_report = args.public_command == "fleet.reports.submit"
        body = report = None
        if is_report:
            report = ReportPayload(args.status, summary=args.summary, percent=args.percent,
                                   pr_url=one_pull_request(args.pr), pr_role=args.pr_role,
                                   artifacts=tuple(args.artifact), issues=tuple(args.issue), skill=args.skill)
        else:
            body = _body(args)
            if derived:
                from ..request_receipts import reply_request_id
                # On args too, so that the result names it (lazy's request_id).
                request_id = args.request_id = reply_request_id(args.message_id, body.authored_sha256)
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
            if sending and getattr(args, "more_to", None):
                return _send_to_each(args, body, request_id, minutes, selected=selected, origin=origin, release=release)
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

            if minutes is not None:
                from ..application_waiting import send_when_free
                return _answer(send_when_free(route, body=body, request_id=request_id,
                                              kind=args.kind if sending else "chat", minutes=minutes,
                                              parent_message_id=parent_message_id))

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
    except MessageIdentityUnavailable as exc:
        raise CommandFailure("unavailable", "local human identity proof is unavailable",
                             retryable=True, release_id=release_id) from exc
    except Exception as exc:
        failure = scope_failure(exc, release_id)
        if failure is None:
            raise
        raise failure from exc
