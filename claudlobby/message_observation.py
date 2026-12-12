"""Independent recording, transport and receiver proof for a bound message."""

from __future__ import annotations

from dataclasses import dataclass

from .message_queries import (MessageNotFoundError, MessageUnavailableError,
                              ReceiptObservation, receipt)
from .request_queries import RequestView
from .task_operations import TaskActor, TaskOperationContext


class MessageScopeMismatch(ValueError):
    """An observed party or retained route differs from the bound request."""


@dataclass(frozen=True)
class MessageObservation:
    request: RequestView
    receiver: ReceiptObservation

    def summary(self, fleet: str) -> dict:
        """Allowlist only recovery facts. No raw route, proof, or message body."""
        request, proof = self.request, self.receiver
        stage = next((s for s in request.stages if s.kind == "recording"), None)
        attempt = request.transmissions[-1] if request.transmissions else None
        return {
            "request_id": request.request_id, "fleet": fleet, "message_id": request.message_id,
            "sender": request.route.caller_alias, "recipient": request.route.recipient_alias,
            "recording": stage.recorded_status if stage else "unknown",
            "recording_proof": stage.proof.status if stage and stage.proof else "unknown",
            "transport": attempt.transport.status if attempt and attempt.transport else "unknown",
            "receipt_observation": proof.receipt_observation,
            "integrity_verdict": proof.integrity_verdict,
            "confirmed": (proof.receipt_observation == "received" and proof.integrity_verdict == "delivered"
                          and proof.sender is not None and proof.destination is not None),
        }


def observe_message(ctx: TaskOperationContext, retained: RequestView, recipient: TaskActor,
                    peer_fleet_uid: str) -> MessageObservation:
    """Read an authorized request only. The caller owns its admission and grant checks."""
    if (retained.operation != "message.send" or retained.host_uid != ctx.host_uid
            or retained.fleet_uid != ctx.fleet_uid or retained.caller_uid != ctx.caller.uid
            or retained.recipient_uid != recipient.uid or retained.message_id is None
            or retained.route is None or retained.route.caller_alias != ctx.caller.alias
            or retained.route.recipient_alias != recipient.alias
            or retained.route.peer_fleet_uid != peer_fleet_uid):
        raise MessageScopeMismatch
    try:
        observed = receipt(ctx, retained.message_id, destination=recipient.alias, wait=0)
    except (MessageNotFoundError, MessageUnavailableError):
        # Native effects can outlive communication recording. Keep the original
        # request and its known transmission history even without receiver proof.
        observed = unavailable_proof(ctx.root, retained)
    if (observed.message_id != retained.message_id
            or observed.sender is not None and (observed.sender.uid != ctx.caller.uid
                                                or observed.sender.alias != ctx.caller.alias)
            or observed.destination is not None and (observed.destination.uid != recipient.uid
                                                     or observed.destination.alias != recipient.alias
                                                     or observed.destination.fleet_uid != peer_fleet_uid)):
        raise MessageScopeMismatch
    return MessageObservation(retained, observed)


def unavailable_proof(root, retained):
    return ReceiptObservation(
        message_id=retained.message_id, root=str(root), sender=None,
        destination=None, receipt_observation="unavailable",
        integrity_verdict="unknown", exit_code=MessageUnavailableError.exit_code,
        code=MessageUnavailableError.code,
        reason="Receiver proof unavailable; retained request does not prove delivery")
