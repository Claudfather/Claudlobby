"""Relay only a site-signed target enrollment receipt through the attached member."""
import hashlib
import json
from urllib.parse import urlsplit

import httpx
import jwt

from .owner_access import AccessDenied
from .owner_connected_http import BINDING_PRECONDITION, ENROLLMENT_ACTION, PREFIX
from .owner_entry_dial import ConnectorTransport
from .owner_ingress import _NAMESPACE
from .workspace_assertion import AssertionRefused, _HOST, _canonical_uuid, _origin, _unique_object
from .workspace_entry_assertion import ENROLLMENT_LIFETIME, ENROLLMENT_PATH, TARGET_ENROLLMENT_PURPOSE, _verify_claims

PURPOSE = TARGET_ENROLLMENT_PURPOSE


def requested_target_receipt(ticket):
    try:
        return jwt.decode(ticket, options={"verify_signature": False}).get("purpose") == PURPOSE
    except (jwt.PyJWTError, RecursionError):
        raise AssertionRefused() from None


def verify_target_receipt(ticket, keys, attachment, member):
    try:
        hints = jwt.decode(ticket, options={"verify_signature": False})
    except (jwt.PyJWTError, RecursionError):
        raise AssertionRefused() from None
    origin = hints.get("private_origin")
    if (not _origin(origin, False) or urlsplit(origin).port is not None
            or not urlsplit(origin).hostname.endswith(".ts.net")
            or not all(_canonical_uuid(hints.get(name)) for name in
                       ("reference_id", "context_generation", "binding_generation"))
            or not all(type(hints.get(name)) is int and 0 < hints[name] < 2**53 for name in ("revision", "binding_revision"))
            or type(hints.get("host_uid")) is not str or not _HOST.fullmatch(hints["host_uid"])):
        raise AssertionRefused()
    native = json.dumps([_NAMESPACE, *member], separators=(",", ":")).encode("ascii")
    fixed = {"purpose": PURPOSE, "aud": attachment.entry_origin + ENROLLMENT_PATH,
        "iss": attachment.issuer, "sub": attachment.subject, "workspace_id": attachment.workspace_id,
        "operational_origin": attachment.operational_origin, "attachment_id": attachment.attachment_id,
        "attachment_generation": attachment.attachment_generation,
        "native_peer_sha256": hashlib.sha256(native).hexdigest()}
    fixed.update({name: hints[name] for name in ("reference_id", "revision", "context_generation",
        "private_origin", "host_uid", "binding_generation", "binding_revision")})
    return _verify_claims(ticket, keys, fixed, ENROLLMENT_LIFETIME)


async def redeem_target_receipt(config, ticket, claims):
    from .owner_read_entry import _verified_enrollment_response

    origin = claims["private_origin"]
    binding = ":".join(claims[k] for k in ("host_uid", "binding_generation", "sub", "workspace_id"))
    headers = {"Origin": claims["operational_origin"], "X-Claudlobby-Owner": "1",
               BINDING_PRECONDITION.decode(): binding, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(transport=ConnectorTransport(config.connector_socket, origin), trust_env=False,
                                follow_redirects=False, timeout=5) as client:
        async with client.stream("POST", origin + PREFIX + ENROLLMENT_ACTION, headers=headers,
                                 json={"ticket_sha256": hashlib.sha256(ticket.encode("ascii")).hexdigest()}) as response:
            if (response.status_code != 200 or response.headers.get(BINDING_PRECONDITION.decode()) != binding
                    or response.headers.get("content-type", "").split(";", 1)[0] != "application/json"
                    or response.headers.get("content-encoding", "identity") != "identity"
                    or "set-cookie" in response.headers or "location" in response.headers):
                raise AccessDenied()
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > 1024:
                    raise AccessDenied()
                body.extend(chunk)
    data = json.loads(body, object_pairs_hook=_unique_object)
    fields = {k: claims[k] for k in ("host_uid", "binding_generation", "binding_revision")}
    if (type(data) is not dict or set(data) != {*fields, "response"}
            or any(type(data[k]) is not type(value) or data[k] != value for k, value in fields.items())):
        raise AccessDenied()
    proof = _verified_enrollment_response(json.dumps({"response": data["response"]}), claims["response_sha256"])
    return {**proof, **fields}
