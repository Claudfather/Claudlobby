"""Initiating account's request pointers and finite operator messaging protocol."""

from dataclasses import replace
import re
import sys
from uuid import uuid4

from .. import pending_requests as pending
from ..command_result import CommandFailure, CommandOutput
from ..request_ids import canonical_request_id


def local_cleanup(host_uid, message):
    def cleanup():
        item = pending.lookup("local", host_uid, message["fleet"], message["request_id"])
        if item and (item.operator, item.recipient) == (message["sender"], message["recipient"]):
            pending.complete(item)
    return cleanup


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


def submit(pointer, deliver):
    """Keep uncertainty recoverable, including a failed output flush."""
    try:
        output = deliver()
    except CommandFailure as failure:
        raise CommandFailure(failure.error.code, str(failure), data=failure.data,
                             release_id=failure.release_id, hint=f"Inspect {pointer.command}") from failure
    return replace(output, lines=(*output.lines, f"Request {pointer.request_id}"),
                   after_flush=lambda: pending.complete(pointer))


def _recipient(fleet, bot):
    if not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value)
               for value in (fleet, bot)):
        raise CommandFailure("invalid_argument", "select one fleet and one bot")
    return f"bot:{fleet}/{bot}"


def validate(command, params):
    """The destination accepts inline text only. No files, caller settings or retries."""
    if not isinstance(params, dict):
        raise CommandFailure("invalid_argument", "invalid message parameters")
    canonical_request_id(params.get("request_id"))
    fleet = params.get("fleet")
    if not isinstance(fleet, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", fleet):
        raise CommandFailure("invalid_argument", "select one fleet")
    if command == "message.send":
        if (params.keys() == {"request_id", "fleet", "to", "text", "kind", "replay_only"}
                and isinstance(params["replay_only"], bool)
                and params["kind"] in ("question", "notice", "chat")
                and isinstance(params["text"], str)):
            _recipient(fleet, params["to"])
            return
    elif command == "request.show" and params.keys() == {"request_id", "fleet", "recipient"}:
        peer = params["recipient"]
        if peer is None or isinstance(peer, str) and peer == _recipient(fleet, peer.split("/")[-1]):
            return
    raise CommandFailure("invalid_argument", "invalid operator message parameters")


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
    return {"request_id": args.request_id, "fleet": args.fleet, "recipient": _recipient(args.fleet, args.to),
            "sender": identity["operator"], "code": code,
            **{k: data.get(k) for k in ("message_id", "recording", "transport", "receipt_observation",
                                        "integrity_verdict")}}


def _validated(data, binding, params, *, sending):
    keys = {"request_id", "fleet", "sender", "recipient", "message_id", "recording",
            "transport", "receipt_observation", "integrity_verdict", "code" if sending else "confirmed"}
    peer = _recipient(params["fleet"], params["to"]) if sending else params["recipient"]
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
        lines = ("{request_id}  {sender} -> {recipient}  recording={recording}  transport={transport}  "
                 "receipt={receipt_observation}  integrity={integrity_verdict}".format(**message),)
        cleanup = (lambda: pending.complete(pointer)) if pointer and message["confirmed"] else None
        return CommandOutput({"host": host, "fleet": fleet, "message": message}, lines=lines,
                             after_flush=cleanup)

    check_id(args)
    bot = args.to.removeprefix(fleet + "/")
    recipient = _recipient(fleet, bot)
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
                             lines=(f"{host}  {recipient}  delivery=received",))

    return submit(pointer, deliver)
