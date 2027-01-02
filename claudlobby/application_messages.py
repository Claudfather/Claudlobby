"""Admitted message orchestration shared by CLI and owner HTTP adapters.

Authentication/runtime admission stay with callers; canonical effects and receipt
proof stay with the existing message owners. No CLI parsing or success rendering.
"""
from __future__ import annotations

from dataclasses import asdict, is_dataclass
import sqlite3
import sys

from .application_result import ApplicationOutcome
from .command_result import CommandFailure
from .phase_timing import phase

_RECEIPT_WAIT_S = 10
# Allow the box read (5s), compaction (60s), a box that holds text (5s), native send (30s), receipt,
# two repair attempts (15s + 12s each) and recording overhead on the host.
OPERATOR_SEND_BUDGET_S = 5 + 60 + 5 + 30 + _RECEIPT_WAIT_S + 2 * (15 + 12) + 20


def _data(route, outcome, *, parent_message_id=None) -> dict:
    alert = asdict(outcome.alert) if is_dataclass(outcome.alert) else None
    from .runtime_admission import runtime_provenance
    data = {**runtime_provenance(route), "fleet": route.selected.fleet.name, "message_id": outcome.message_id,
            "sender": {"uid": route.caller.uid, "alias": route.caller.alias},
            "destination": {"uid": route.peer.uid, "alias": route.peer.alias},
            "recording": outcome.recording, "request_persisted": outcome.request_persisted,
            "transport": outcome.delivery, "delivery": outcome.delivery,
            "transport_reason": outcome.transport_reason,
            "receipt_observation": None, "integrity_verdict": None,
            "replayed": outcome.replayed, "alert": alert}
    if parent_message_id is not None:
        data["reply_to_message_id"] = parent_message_id
    return data


def _repeat_hint(data) -> str | None:
    """What a sender does after the recipient's compaction refused its send (#3041). None without a complete
    record of that send: a retry is refused then."""
    from .message_transport import COMPACTING
    recorded = (data.get("recording") in ("committed", "unchanged")  # unchanged: a report run again
                and data.get("transmission_recording", "committed") == "committed"
                and data.get("request_persisted") is True)
    if not recorded or COMPACTING not in (data.get("transport_reason"), data.get("reason")):
        return None
    return ("Nothing was sent. When the compaction is over, usually within a few minutes, "
            "run the same command again with --retry-uncertain.")


def _effect_failure(code, message, *, data, request_id, release_id):
    """Keep native-effect evidence visible in human output as well as JSON."""
    detail = (f"message {data.get('message_id') or 'unknown'}: "
              f"recording {data.get('recording', 'unknown')}; "
              f"request persisted {str(data.get('request_persisted', False)).lower()}; "
              f"delivery {data.get('delivery', 'unknown')}")
    if data.get("alert") is not None:
        channels = data["alert"]
        detail += "; fleet alert " + ", ".join(
            f"{name}={channels[name]['status']}" for name in ("manager", "telegram"))
    return CommandFailure(code, f"{detail}. {message}", data=data, release_id=release_id,
                          hint=_repeat_hint(data) or f"Inspect claudlobby --json request show {request_id}; "
                                                     "do not automatically resend.")


def _sent(what: str, unconfirmed: bool, code: int | None, reason: str | None, pressed: int = 0) -> str:
    """How an answer without a receipt opens. An ``unconfirmed`` send typed the text: with ``code`` 3 it withheld its
    Enter, with 0 it pressed Enter and could not read the pane after it, for the transport's ``reason``; ``pressed``
    counts the repair's Enters after it."""
    if not unconfirmed:
        return f"{what} was submitted"
    if pressed:
        return f"{what} was typed, and Enter was pressed on a second look"
    if code == 0:
        return f"{what} was typed, but the send did not see it go in: {reason}"
    return f"{what} was typed, but the send did not submit it: {reason or 'Enter was not pressed'}"


def _alert_tiers(route):
    # Ask the runtime's existing tier-order owner for the selected fleet.
    # A caller's ambient bot env can belong to another fleet under --fleet.
    from .env_tiers import resolve
    from .recording_alerts import _TIER_KEYS
    try:
        selected = resolve(route.selected.paths, bot_name=route.selected.fleet.manager,
                           fleet_name=route.selected.fleet.name)
    except (OSError, ValueError, RuntimeError):
        return {}, False
    return {key: selected[key].value for key in _TIER_KEYS if key in selected}, True


def waits_answer(route, data) -> ApplicationOutcome:
    """What the sender of a message, or of an assignment's instructions, reads while it waits for its recipient (#3578),
    or for its recipient's input box, which refused it just now (#2842)."""
    from .planned_restart import bot_of
    from .waiting_messages import FOLDER, UNTIL, standing

    refused = data["transport"] == "failed"
    data = {**data, "delivery": "held", "held_for": "box" if refused else "idle",
            **({} if refused else {"transport": "not_attempted"})}
    team, bot = route.peer_context.fleet.name, bot_of(route.peer.alias)
    waits = standing(route.selected.paths.root, data["message_id"])
    if waits is None:  # the framework took it up just now
        note = "the framework is delivering this message now; its receipt says whether it arrived"
    else:
        data.update(waits)
        if "reason" in data and data["held_for"] == "box" and not refused:
            data["reason"] = None  # it names the wait for a free bot
        latest = waits["held_until"] + (" or its assignment's deadline" if "assignment_id" in data else "")
        why = f"{data.get('transport_reason') or data.get('reason')}, so " if refused else ""
        note = (f"{why}this message waits until {UNTIL[data['held_for']].format(bot)}, at the latest until {latest}, "
                f"with {waits['waiting_before']} before it; if it does not go in, the framework tries for a day to tell you why")
        if "replaces" in data:
            note += f". It takes the place of {data['replaces']}, which waited with older instructions"
        if not route.caller.alias.startswith(f"bot:{team}/"):
            data["held_in"] = f"{FOLDER}/{team}/{bot}"
            note += f". Until then its text lies on this computer in {data['held_in']}, which only this user can read"
    return ApplicationOutcome({**data, "delivery_note": note}, release_id=route.release_id)


def deliver_bound_assignment(ctx, route, *, body, request_id, assignment_id, retry_uncertain=False, keep=None,
                             waiting=None, ended=None, notes=None) -> ApplicationOutcome:
    """Deliver an assignment's instructions over an authorized, frozen route, and observe their receipt.

    The caller holds runtime mutation admission and proved that the route's worker is the assignment's.
    ``keep``, ``waiting`` and ``ended`` are assignment_delivery.deliver's, for instructions that wait until their
    worker is free (application_waiting). Those that the worker's input box refuses wait there too, until the box
    takes them, and are no failure. ``notes`` is its search for vault notes.
    """
    from .application_waiting import behind_its_own, keep_refused
    from .assignment_delivery import deliver
    from .message_operations import read_recipient_box, repair_held_delivery
    from .message_queries import MessageQueryError, receipt
    from .message_transport import typed_unconfirmed
    from .operation_context import OperationContextError, OperationContextUnavailableError
    from .plane.migrations import DowngradeError
    from .plane.schema_state import PendingMigrationError
    from .runtime_admission import runtime_provenance

    package, release_id = route.selected.paths.package, route.release_id
    own = None  # what a copy of instructions that the command sends now would hold
    if keep is None and waiting is None and ended is None:
        own = {"body": body, "request_id": request_id, "kind": "chat", "parent_message_id": None,
               "assignment_id": assignment_id, "notes": notes}
        keep = behind_its_own(route, **own)
    # The box just before the send, for the chip repair (#2105).
    box_before = None if keep is not None or ended is not None else read_recipient_box(route, package)
    result = deliver(ctx, route, package, request_id, assignment_id, body, retry_uncertain=retry_uncertain,
                     keep=keep, waiting=waiting, ended=ended, notes=notes)
    data = {"fleet": route.selected.fleet.name, "task_id": result.task_id,
            "assignment_id": result.assignment_id, "message_id": result.message_id,
            "sender": {"uid": route.caller.uid, "alias": route.caller.alias},
            "destination": {"uid": route.peer.uid, "alias": route.peer.alias},
            "recording": result.recording, "transmission_recording": result.transmission_recording,
            "request_persisted": result.request_persisted, "transport": result.delivery,
            "delivery": result.delivery, "replayed": result.replayed,
            "attempt_no": result.attempt_no, "receipt_observation": None,
            "integrity_verdict": None, "reason": result.reason, **runtime_provenance(route),
            **({} if result.replaces is None else {"replaces": result.replaces}),
            **({} if result.history is None else {"history": result.history}),
            **({} if result.notes is None else {"notes": result.notes})}
    if result.delivery == "held":
        return waits_answer(route, data)
    # The transport withheld its Enter (rc 3, #1236), or could not read the pane after it
    # (rc 0): the receipt wait and held-box repair decide (#2105).
    unconfirmed = typed_unconfirmed(result.delivery, result.native_returncode)
    sent = _sent("assignment", unconfirmed, result.native_returncode, result.reason)
    if result.delivery != "submitted" and not unconfirmed:
        if (own and result.delivery == "failed" and not result.replayed and result.request_persisted
                and keep_refused(route, result.reason, message_id=result.message_id, **own)):
            return waits_answer(route, data)
        code = "delivery_failed" if result.delivery == "failed" else "delivery_unknown"
        message = "assignment intent recorded; native delivery was not confirmed; inspect request"
        if result.delivery == "failed" and result.replaces is not None:
            message += (f". Neither these instructions nor the older ones that waited ({result.replaces}) go in, "
                        "so deliver these again once the cause is gone")
        raise _effect_failure(code, message, data=data, request_id=request_id, release_id=release_id)
    try:
        observed = receipt(ctx, result.message_id, destination=route.peer.alias,
                           wait=_RECEIPT_WAIT_S)
        repair, observed = repair_held_delivery(
            route, package, result.message_id, first=observed,
            # A repeat that sent nothing has no box "just before its send".
            box_before=None if result.replayed else box_before,
            observe=lambda wait: receipt(ctx, result.message_id,
                                         destination=route.peer.alias, wait=wait))
        if repair is not None:
            data["enter_repair"] = repair.as_dict()
            sent = _sent("assignment", unconfirmed, result.native_returncode, result.reason, repair.pressed)
    except (OperationContextUnavailableError, OperationContextError,
            MessageQueryError, PendingMigrationError, DowngradeError,
            OSError, sqlite3.Error) as exc:
        data["receipt_observation"] = "unavailable"
        data["integrity_verdict"] = "unknown"
        raise _effect_failure("delivery_unknown",
                             f"{sent}; final receipt proof is unavailable",
                             data=data, request_id=request_id, release_id=release_id) from exc
    data["receipt_observation"] = observed.receipt_observation
    data["integrity_verdict"] = observed.integrity_verdict
    if (observed.sender is None or observed.destination is None
            or observed.sender.uid != route.caller.uid
            or observed.sender.alias != route.caller.alias
            or observed.destination.uid != route.peer.uid
            or observed.destination.alias != route.peer.alias):
        data["integrity_verdict"] = "unknown"
        raise _effect_failure("delivery_unknown",
                             f"{sent}; receipt identities differ from the frozen route",
                             data=data, request_id=request_id, release_id=release_id)
    if (observed.exit_code == 0 and observed.receipt_observation == "received"
            and observed.integrity_verdict == "delivered"):
        data["delivery"] = "received"
    elif observed.integrity_verdict in {"truncated", "altered"}:
        data["delivery"] = "failed"
        raise _effect_failure("delivery_failed",
                             "assignment receiver proof shows a byte mismatch; inspect request",
                             data=data, request_id=request_id, release_id=release_id)
    else:
        raise _effect_failure("delivery_unknown",
                             f"{sent}; final receiver proof is incomplete",
                             data=data, request_id=request_id, release_id=release_id)
    if result.request_persisted is not True:
        raise _effect_failure("delivery_unknown",
                             "assignment received; request history was not retained reliably; inspect request",
                             data=data, request_id=request_id, release_id=release_id)
    return ApplicationOutcome(data, release_id=release_id)


def deliver_bound_message(route, *, body=None, report=None, request_id,
                          kind="chat", parent_message_id=None,
                          retry_uncertain=False, caller_context=None,
                          require_durable_request=False, provenance=None, replay_only=False,
                          emitter=None, keep=None, waiting=None, ended=None) -> ApplicationOutcome:
    """Send and observe an authorized, frozen route under the caller's runtime admission.

    The caller must already hold runtime mutation admission and authorize the
    route and any reply parent. This helper does not authenticate a browser or
    authorize an actor; a browser gateway must do that before calling it.
    ``caller_context`` is a prebound TaskOperationContext for a human caller;
    generated callers are bound from the route's origin for receipt lookup.
    Operator and owner sends require a durable request and native reservation.
    Generated callers retain the default best-effort recording behavior.
    ``provenance`` is the connected session's record for a new message receipt;
    a report never carries one.
    ``keep``, ``waiting`` and ``ended`` are send_message's, for a message that waits until its
    recipient is free (application_waiting). A bot's message that the recipient's input box refuses
    waits there too, until the box takes it, and is no failure.
    """
    from .application_waiting import behind_its_own, keep_refused
    from .message_operations import (read_recipient_box, repair_held_delivery,
                                      send_message, send_unlinked_report)
    from .message_queries import MessageQueryError, receipt
    from .message_transport import typed_unconfirmed
    from .operation_context import (OperationContextError, OperationContextUnavailableError,
                                     bind_task_context)
    from .plane.migrations import DowngradeError
    from .plane.schema_state import PendingMigrationError
    from .planned_restart import HELD_CODE, bot_of, describe
    from .waiting_messages import CODE as WAITS

    package = route.selected.paths.package
    release_id = route.release_id
    if ((caller_context is None) != (route.origin is not None)
            or caller_context is not None and caller_context.caller != route.caller):
        raise CommandFailure("conflict", "message caller context differs from the frozen route",
                             release_id=release_id)
    if report is not None and require_durable_request:
        raise CommandFailure("conflict", "durable message admission does not accept a report",
                             release_id=release_id)

    kind = "answer" if parent_message_id is not None else kind
    own = None  # what a copy of a message that the command sends now would hold
    if report is None and keep is None and waiting is None and ended is None:
        own = {"body": body, "request_id": request_id, "kind": kind, "parent_message_id": parent_message_id}
        keep = behind_its_own(route, **own)
    trusted_tiers, tiers_available = _alert_tiers(route)
    # The box just before the send, for the chip repair (#2105).
    with phase("box read"):
        box_before = None if keep is not None or ended is not None else read_recipient_box(route, package)
    if report is not None:
        outcome = send_unlinked_report(route, package, report,
                                       request_id=request_id,
                                       retry_uncertain=retry_uncertain,
                                       trusted_tiers=trusted_tiers)
    else:
        with phase("record and submit"):
            outcome = send_message(route, package, body,
                                   request_id=request_id,
                                   kind=kind,
                                   parent_message_id=parent_message_id,
                                   retry_uncertain=retry_uncertain,
                                   require_durable_request=require_durable_request, replay_only=replay_only,
                                   trusted_tiers=trusted_tiers, provenance=provenance,
                                   # A person's message has no retry (operator_messages), so it goes in.
                                   repeatable=route.origin is not None, keep=keep, waiting=waiting, ended=ended,
                                   **({} if emitter is None else {"emitter": emitter}))
    data = _data(route, outcome, parent_message_id=parent_message_id)
    if report is not None:
        data["report_status"] = report.status
        data["task_id"] = data["assignment_id"] = None
    if outcome.code == "recording_degraded":
        if not tiers_available and (data["alert"] is None
                                    or data["alert"]["telegram"]["status"] == "unconfigured"):
            if data["alert"] is not None:
                from .recording_alerts import ChannelOutcome
                availability = data["alert"]["telegram"]["debounce_available"]
                data["alert"]["telegram"] = asdict(
                    ChannelOutcome("failed", availability, "selected_tiers_unavailable"))
            print(f"recording-alert: fleet={route.selected.fleet.name} request={request_id} "
                  "channel=telegram status=failed reason=selected_tiers_unavailable",
                  file=sys.stderr)
        raise _effect_failure("recording_degraded",
                             "message recording is degraded; inspect the request before retrying",
                             data=data, request_id=request_id, release_id=release_id)
    if outcome.code == HELD_CODE:
        # The recipient is restarting for an update: the restore delivers this once. Not a failure,
        # nothing to resend, and nothing for anyone to decide.
        data["delivery_note"] = describe(bot_of(route.peer.alias)) + "; this message reaches it then"
        return ApplicationOutcome(data, release_id=release_id)
    if outcome.code == WAITS:
        return waits_answer(route, data)
    # rc 3 (#1236): the box never showed the payload, so the transport
    # withheld its Enter. rc 0: nobody could read the pane after the Enter.
    # The text can still land, or be in; the receipt wait and the held-box
    # repair below decide (#2105).
    native_code = getattr(outcome, "native_returncode", None)
    unconfirmed = typed_unconfirmed(outcome.delivery, native_code)
    sent = _sent("message", unconfirmed, native_code, outcome.transport_reason)
    if outcome.delivery != "submitted" and not unconfirmed:
        if (own and outcome.delivery == "failed" and not outcome.replayed
                and keep_refused(route, outcome.transport_reason, message_id=outcome.message_id, **own)):
            return waits_answer(route, data)
        code = "delivery_failed" if outcome.delivery == "failed" else "delivery_unknown"
        raise _effect_failure(code, "message transport was not confirmed; inspect the request",
                             data=data, request_id=request_id, release_id=release_id)
    # A tmux success is only submission. This read owns the final byte
    # integrity verdict. It never resends the native payload; when no
    # receipt came, the owner may press the Enter a held box waits for.
    try:
        ctx = (caller_context if caller_context is not None else
               bind_task_context(route.selected, origin=route.origin))
        with phase("receipt wait"):
            observed = receipt(ctx, outcome.message_id, destination=route.peer.alias,
                               wait=_RECEIPT_WAIT_S)
        # A strict owner replay only inspects retained evidence. Even an Enter
        # repair is a native effect and must not follow a repeated request UUID.
        if not (require_durable_request and outcome.replayed):
            with phase("repair check"):
                repair, observed = repair_held_delivery(
                    route, package, outcome.message_id, first=observed,
                    # As in deliver_bound_assignment.
                    box_before=None if outcome.replayed else box_before,
                    observe=lambda wait: receipt(ctx, outcome.message_id,
                                                 destination=route.peer.alias, wait=wait))
                if repair is not None:
                    data["enter_repair"] = repair.as_dict()
                    sent = _sent("message", unconfirmed, native_code, outcome.transport_reason, repair.pressed)
    except (OperationContextUnavailableError, OperationContextError,
            MessageQueryError, PendingMigrationError, DowngradeError,
            OSError, sqlite3.Error) as exc:
        data["receipt_observation"] = "unavailable"
        data["integrity_verdict"] = "unknown"
        raise _effect_failure("delivery_unknown",
                             f"{sent}; final receipt proof is unavailable",
                             data=data, request_id=request_id, release_id=release_id) from exc
    if (observed.sender is None or observed.destination is None
            or observed.sender.uid != route.caller.uid
            or observed.sender.alias != route.caller.alias
            or observed.destination.uid != route.peer.uid
            or observed.destination.alias != route.peer.alias):
        data["receipt_observation"] = observed.receipt_observation
        data["integrity_verdict"] = "unknown"
        raise _effect_failure("delivery_unknown",
                             f"{sent}; receipt identities differ from the frozen route",
                             data=data, request_id=request_id, release_id=release_id)
    data["receipt_observation"] = observed.receipt_observation
    data["integrity_verdict"] = observed.integrity_verdict
    if observed.integrity_verdict == "delivered":
        data["delivery"] = "received"
    elif observed.integrity_verdict in {"truncated", "altered"}:
        data["delivery"] = "failed"
        raise _effect_failure("delivery_failed",
                             "message receiver proof shows a byte mismatch; inspect the request",
                             data=data, request_id=request_id, release_id=release_id)
    else:
        raise _effect_failure("delivery_unknown",
                             f"{sent}; {observed.reason}"
                             if observed.code == "unavailable" and observed.reason else
                             f"{sent}; final receiver proof is incomplete",
                             data=data, request_id=request_id, release_id=release_id)
    return ApplicationOutcome(data, release_id=release_id)
