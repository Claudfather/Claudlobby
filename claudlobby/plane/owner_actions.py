"""Fixed owner HTTP action dispatch; no identity creation or retries."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
from uuid import UUID

from ..activation_identity import read_current_identity_bindings
from ..active_config import resolve_active_context
from ..context import resolve_paths
from ..operation_context import (bind_task_context, OperationContextError,
                                 OperationContextUnavailableError)
from ..message_payload import MessageBody
from ..phase_timing import phase
from ..request_receipts import ReceiptConflict, semantic_digest
from .owner_action_authorization import action_authorization
from .owner_access import ACTION_DENIALS, AccessDenied, AccessPending, AccessUnavailable, VerifiedReader
from .owner_messages import OwnerMessages
from .owner_action_binding import check_owner_binding
from .owner_source import inspect_source


def _exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise AccessDenied("invalid_action_body")


def _text(value, limit=240):
    if not isinstance(value, str) or not value or len(value) > limit:
        raise AccessDenied("invalid_action_body")


def _body(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise AccessDenied("invalid_action_body")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise AccessDenied("invalid_action_body") from exc


def request_fields(action, payload, *, target):
    """The fields of a version-1 operation that its answer repeats, after a check of their shape."""
    fields = {"request_id", "kind", "scope", "target", "submitted_at"}
    _exact(payload, fields | ({"body"} if action == "send" else set()))
    _exact(payload["scope"], {"workspace", "host", "fleet", "viewer"})
    _exact(payload["target"], target)
    for value in (*payload["scope"].values(), payload["target"]["recipient"]):
        _text(value)
    try:
        if not isinstance(payload["request_id"], str) or str(UUID(payload["request_id"])) != payload["request_id"]:
            raise ValueError
        _text(payload["submitted_at"])
        datetime.fromisoformat(payload["submitted_at"].replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError) as exc:
        raise AccessDenied("invalid_action_body") from exc
    return fields


def _opaque(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False,
        separators=(",", ":")).encode()).hexdigest()


class ActionNotStarted(Exception):
    """This send invocation refused before entering any message adapter.

    Does not classify prior uses of the UUID or authorize an automatic retry.
    """
    def __init__(self, refusal):
        self.refusal = refusal
        super().__init__("action submission not started")


class OwnerActions:
    def __init__(self, root: Path, *, package=None, authorization):
        paths = resolve_paths(root=root, package=package)
        self.root, self.package = paths.root, paths.package
        self.authorization = action_authorization(self.root, authorization)
        from .owner_nudge_actions import OwnerNudgeActions
        from .owner_feedback_actions import OwnerFeedbackActions
        self.nudges = OwnerNudgeActions(self.root, package=self.package, authorization=self.authorization)
        from .owner_answers import OwnerAnswers
        self.feedback = OwnerFeedbackActions(self.root, package=self.package, authorization=self.authorization)
        self.answers = OwnerAnswers(self.root, package=self.package, authorization=self.authorization)

    def dispatch(self, operation, reader, payload):
        if operation == "context":
            return self.context(reader, payload)
        if operation == "prepare":
            return self.prepare(reader, payload)
        return self.operation(operation, reader, payload)

    def _task_action(self, kind):
        if kind == "nudge":
            return self.nudges
        if kind == "feedback":
            return self.feedback
        if kind == "answer":
            return self.answers
        raise AccessDenied("unsupported_owner_action")

    def _context(self, reader: VerifiedReader, room: str):
        context, grant, _ = self._bound_context(reader, room)
        return context, grant

    def _bound_context(self, reader: VerifiedReader, room: str):
        """The context, its grant and the one binding snapshot both hashes used."""
        _text(room)
        host = inspect_source(self.root)
        # Session admission precedes configuration/registry access.
        access = self.authorization
        access.authorize_read(reader.token, reader.principal, host_uid=host, lent=True)
        bindings = read_current_identity_bindings(self.root, room, package=self.package)
        grant = access.authorize_message(reader.token, reader.principal,
            host_uid=host, fleet_uid=bindings["fleet_uid"])
        selected = resolve_active_context(root=self.root, fleet=room, package=self.package)
        ctx = bind_task_context(selected, operator_alias=grant.actor_alias)
        if ctx.context.fleet.name != room:
            raise AccessDenied("message_binding_changed")
        check_owner_binding(ctx, host=host, bindings=bindings, grant=grant,
                            refusal="message_binding_changed")
        # The team's configured manager, the lead the nudge and feedback contexts name, is marked so a
        # new message can be addressed to it by default; every declared bot stays a recipient.
        lead = selected.fleet.manager
        recipients = [{"id": actor.uid, "label": name, **({"lead": True} if name == lead else {})}
                      for name, actor in sorted(ctx.bots.items())]
        if not 1 <= len(recipients) <= 100:
            raise AccessUnavailable("owner actions unavailable")
        binding = access.scope_binding(reader, host)
        scope = {"workspace": _opaque([str(self.root), host, binding]), "host": host,
            "fleet": room, "viewer": _opaque([grant.fleet_uid, reader.principal.namespace,
                reader.principal.subject, grant.owner.revision, grant.generation,
                grant.actor_uid, grant.actor_alias, binding])}
        return {"version": 1, "room": room, "scope": scope, "simulation": False,
                "recipients": recipients, "actions": ["message"],
                # Display identity, admitted above with the exact message grant: the id, and the name
                # this team's messages, tasks and check-ins carry for the same person.
                "viewer_actor_uid": grant.actor_uid, "viewer_alias": grant.actor_alias}, grant, binding

    def context(self, reader, payload):
        if type(payload) is dict and "kind" in payload:
            return self._task_action(payload["kind"]).context(reader, payload)
        _exact(payload, {"room"})
        try:
            context, grant = self._context(reader, payload["room"])
        except AccessDenied as exc:
            # Only this read asks: the session was admitted and this team has no message grant. While
            # a card-approved Launch's finish is writing it or about to, say so (a refusal that will
            # lift); otherwise refuse as before. Sends and receipts never ask and refuse as they did.
            if exc.code != ACTION_DENIALS["message"]:
                raise
            pending = self.authorization.messages_pending(payload["room"])
            try:
                # Once more, admission included: a finish that wrote the grant (and its outcome) after
                # the first read is admitted now rather than refused for having just finished.
                context, grant = self._context(reader, payload["room"])
            except AccessDenied as again:
                if pending and again.code == ACTION_DENIALS["message"]:
                    raise AccessPending() from None
                raise
        self._recheck(reader, context, grant)
        return context

    def _recheck(self, reader, context, grant):
        fresh, current = self._context(reader, context["room"])
        if fresh != context or current != grant:
            raise AccessDenied("message_binding_changed")

    def prepare(self, reader, payload):
        if type(payload) is not dict:
            raise AccessDenied("invalid_action_body")
        if payload.get("kind") == "answer":  # like a message, it is sent without a preparation
            raise AccessDenied("unsupported_owner_action")
        return self._task_action(payload.get("kind")).prepare(reader, payload)

    def admit_response(self, action, reader, result):
        if result.get("kind") == "answer" or result.get("actions") == ["answer"]:
            return self.answers.admit_response(action, reader, result)
        if result.get("version") == 2:
            # Context has one declared capability; operations retain its kind.
            if action == "context":
                declared = result.get("actions")
                if type(declared) is not list or len(declared) != 1:
                    raise AccessDenied("unsupported_owner_action")
                kind = declared[0]
            else:
                kind = result.get("kind")
            return self._task_action(kind).admit_response(action, reader, result)
        room = result["room"] if action == "context" else result["scope"]["fleet"]
        current, _ = self._context(reader, room)
        if action == "context":
            if result != current:
                raise AccessDenied("message_binding_changed")
        elif (result["scope"] != current["scope"] or result["target"]["recipient"]
              not in {item["id"] for item in current["recipients"]}):
            raise AccessDenied("message_binding_changed")

    def _prepare_operation(self, action, reader, payload):
        fields = request_fields(action, payload, target={"recipient", "task_id"})
        if payload["kind"] != "message" or payload["target"]["task_id"] is not None:
            raise AccessDenied("unsupported_owner_action")
        if action == "send":
            _body(payload["body"])
        room = payload["scope"]["fleet"]
        context, grant, binding = self._bound_context(reader, room)
        if (payload["scope"] != context["scope"] or payload["target"]["recipient"]
                not in {item["id"] for item in context["recipients"]}):
            raise AccessDenied("action_scope_mismatch")
        adapter = OwnerMessages(self.root, package=self.package, authorization=self.authorization)
        options = dict(fleet=context["room"], fleet_uid=grant.fleet_uid,
            recipient_uid=payload["target"]["recipient"], request_id=payload["request_id"],
            expected_grant=grant)
        # The connected session that sent it, from the binding its scope was
        # checked against.
        provenance = {"carrier": "connected", "account": binding["binding"]["subject"],
                      "binding_revision": binding["binding"]["revision"]}
        if action == "send":
            self._recheck(reader, context, grant)
        return fields, context, grant, adapter, options, provenance

    def operation(self, action, reader, payload):
        if type(payload) is dict and payload.get("kind") in ("nudge", "feedback", "answer"):
            return self._task_action(payload["kind"]).operation(action, reader, payload)
        try:
            with phase("checks"):
                fields, context, grant, adapter, options, provenance = self._prepare_operation(
                    action, reader, payload)
        except (AccessDenied, AccessUnavailable, OperationContextError) as exc:
            if action == "send":
                raise ActionNotStarted(exc) from exc
            raise
        observed, conflicting_send = None, False
        if action == "send":
            # Every failure from adapter entry onward is potentially post-effect.
            try:
                with phase("send"):
                    observed = adapter.send_and_inspect(reader, **options, text=payload["body"], provenance=provenance)
            except (AccessDenied, AccessUnavailable):
                raise
            except ReceiptConflict:
                # Existing proof may be for a different body under this UUID.
                # Never present it as delivery of the newly submitted text.
                conflicting_send = True
            except Exception:
                # An exception can follow a native effect. Inspect the ORIGINAL
                # UUID only; neither failure nor missing history licenses resend.
                pass
        status = "unknown"
        try:
            if conflicting_send:
                self._recheck(reader, context, grant)
                return {"version": 1, **{key: payload[key] for key in fields},
                        "status": "unknown"}
            if observed is None:  # a receipt was asked for, or the send or its look failed
                with phase("inspect"):
                    observed = adapter.inspect(reader, **options)
            if action == "send":
                # Recovery may find an older use of this UUID after validation
                # or activation failed before the canonical reservation check.
                body = MessageBody.from_input(payload["body"])
                expected = semantic_digest({"body": body.text.encode("utf-8"), "kind": "chat"})
                if observed.request.semantic_sha256 != expected:
                    raise ReceiptConflict("submission does not match retained request")
            proof = observed.receiver
            if (proof.integrity_verdict == "delivered" and proof.receipt_observation == "received"
                    and proof.sender is not None and proof.sender.uid == grant.actor_uid
                    and proof.destination is not None and proof.destination.uid == options["recipient_uid"]):
                status = "delivered"
            elif any(stage.kind == "recording" and stage.expected_facts
                     and all(fact.family == "communication" for fact in stage.expected_facts) and stage.proof is not None
                     and stage.proof.status == "committed" for stage in observed.request.stages):
                status = "recorded"
        except (AccessDenied, AccessUnavailable):
            raise
        except Exception:
            pass
        with phase("recheck"):
            self._recheck(reader, context, grant)
        return {"version": 1, **{key: payload[key] for key in fields},
                "status": status}
