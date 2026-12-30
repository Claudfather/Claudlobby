"""Initiating account's request pointers and finite operator messaging protocol."""

from dataclasses import replace
import re
import sys
from uuid import uuid4

from .. import pending_requests as pending
from ..command_result import CommandFailure, CommandOutput
from ..request_ids import canonical_request_id
from ..operator_protocol import recipient_alias


def bots_only(args):
    """A message that waits (#3578) ends with a message to its sender, which a person has no session for."""
    if getattr(args, "when_idle", None) is not None:
        raise CommandFailure("invalid_argument", "--when-idle is for a bot's message: nothing could tell a person that "
                                                 "the message did not go in")
    if getattr(args, "more_to", None):
        raise CommandFailure("invalid_argument", "more than one --to is for a bot's message: a person's send names one "
                                                 "recipient. Nothing was sent")


def check_id(args):
    if args.retry_uncertain:
        raise CommandFailure("invalid_argument", "inspect request show instead of retrying an operator send")
    if args.request_id is not None:
        return canonical_request_id(args.request_id)
    if not sys.stdin.isatty():
        raise CommandFailure("invalid_argument", "supply a stable --request-id UUID outside a terminal")


def prepare(args, *, host, binding, host_uid, operator, fleet, recipient, launcher=None):
    implicit = args.request_id is None
    if implicit:
        from ..remote_operator import confirm
        pending.check_implicit(host_uid, recipient)
        if not confirm(f"Send as {operator} on {host} ({host_uid}) to {recipient}?"):
            raise CommandFailure("invalid_argument", "send cancelled. Supply --request-id UUID for automation")
        args.request_id = str(uuid4())
    return pending.reserve(host=host, binding=binding, host_uid=host_uid, operator=operator,
                           fleet=fleet, recipient=recipient, request_id=args.request_id, implicit=implicit,
                           launcher=launcher)


def submit(pointer, deliver, *, replay_only=False):
    """Keep uncertainty recoverable, including a failed output flush."""
    try:
        output = deliver()
    except CommandFailure as failure:
        if (not replay_only and failure.error.code == "not_found"
                and failure.data.get("transport") == "not_attempted"
                and all(failure.data.get(key) is None for key in
                        ("message_id", "recording", "receipt_observation", "integrity_verdict"))):
            raise CommandFailure("not_found", "bot is not in the published fleet", data=failure.data,
                                 after_flush=lambda: pending.complete(pointer)) from failure
        raise CommandFailure(failure.error.code, str(failure), data=failure.data,
                             release_id=failure.release_id, hint=f"Inspect {pointer.command}") from failure
    return replace(output, lines=(*output.lines, f"Request {pointer.request_id}"),
                   after_flush=lambda: pending.complete(pointer))


def receive(root, params, identity):
    from types import SimpleNamespace
    from .message_write import dispatch

    args = SimpleNamespace(**params, public_command="message.send", root=root, seed=False,
                           file=None, retry_uncertain=False)
    try:
        result = dispatch(args, expected_identity=identity)
        data, code = result.data, None
    except CommandFailure as exc:
        data, code = exc.data, exc.error.code
    # Frame failures too. A disconnected client cannot distinguish refusal
    # from an attempted send unless the bound response arrived intact.
    return {"request_id": args.request_id, "fleet": args.fleet, "recipient": recipient_alias(args.fleet, args.to),
            "sender": identity["operator"], "code": code,
            **{k: data.get(k) for k in ("message_id", "recording", "transport", "receipt_observation",
                                        "integrity_verdict")}}


def _validated(data, binding, params, *, sending):
    keys = {"request_id", "fleet", "sender", "recipient", "message_id", "recording",
            "transport", "receipt_observation", "integrity_verdict", "code" if sending else "confirmed"}
    if not sending:
        keys.add("recording_proof")
    peer = recipient_alias(params["fleet"], params["to"]) if sending else params["recipient"]
    if (data.keys() != keys or data["sender"] != binding.operator
            or data["fleet"] != params["fleet"] or data["request_id"] != params["request_id"]
            or not isinstance(data["recipient"], str)
            or not re.fullmatch(r"bot:" + re.escape(params["fleet"]) + r"/[A-Za-z0-9_-]+", data["recipient"])
            or peer is not None and data["recipient"] != peer
            or not all((sending and value is None) or isinstance(value, str) and value.isprintable()
                       for k, value in data.items() if k != "confirmed")):
        raise CommandFailure("release_mismatch", "unexpected message response")
    verified = (data["receipt_observation"] == "received" and data["integrity_verdict"] == "delivered"
                and bool(data["message_id"]))
    if ((sending and data["code"] is None and not verified)
            or (not sending and data["confirmed"] is not verified)):
        raise CommandFailure("release_mismatch", "inconsistent receiver evidence")
    return data


def remote(args):
    from ..remote_operator import bound_host, remote_operation
    from .message_write import _body

    host, fleet = args.operator_host, args.fleet
    if not fleet:
        raise CommandFailure("invalid_argument", "select --fleet for a remote message or request")
    if args.public_command == "request.show":
        request_id = canonical_request_id(args.request_id)
        binding = bound_host(host)
        pointer = pending.lookup(host, binding.fingerprint, fleet, request_id)
        params = {"request_id": request_id, "fleet": fleet, "recipient": pointer.recipient if pointer else None}
        reply = remote_operation(host, "request.show", params, binding=binding)
        message = _validated(reply, binding, params, sending=False)
        from .request_read import message_line
        lines = (f"{request_id}  {message_line(message)}",)
        cleanup = (lambda: pending.complete(pointer)) if pointer and message["confirmed"] else None
        return CommandOutput({"host": host, "fleet": fleet, "message": message}, lines=lines,
                             after_flush=cleanup)

    bots_only(args)
    check_id(args)
    bot = args.to.removeprefix(fleet + "/")
    recipient = recipient_alias(fleet, bot)
    text = _body(args).text
    binding = bound_host(host)
    pointer, replay_only = prepare(
        args, host=host, binding=binding.fingerprint, host_uid=binding.host_uid,
        operator=binding.operator, fleet=fleet, recipient=recipient)
    params = {"fleet": fleet, "to": bot, "kind": args.kind, "text": text,
              "request_id": args.request_id, "replay_only": replay_only}

    def deliver():
        try:
            reply = remote_operation(host, "message.send", params, binding=binding)
            data = _validated(reply, binding, params, sending=True)
        except CommandFailure as exc:
            raise CommandFailure("delivery_unknown", "no verified reply. Delivery is unknown") from exc
        code = data.pop("code")
        if code is not None:
            if code not in {"invalid_argument", "conflict", "not_found", "unavailable", "release_mismatch",
                            "recording_degraded", "delivery_failed", "delivery_unknown"}:
                code = "delivery_unknown"
            raise CommandFailure(code, "remote send did not confirm delivery", data=data)
        return CommandOutput({"host": host, **data, "delivery": "received"},
                             lines=(f"{host}  {recipient}  delivery=received",
                                    f"Verify with {pointer.command}"))

    return submit(pointer, deliver, replay_only=replay_only)
