"""Approve an attached workspace member on a separately selected private target."""
import asyncio
import base64
import hashlib
import hmac
from ipaddress import ip_address
import json
from pathlib import Path
from urllib.parse import urlsplit

from ..plane.owner_access import AccessDenied, AccessUnavailable
from ..plane.owner_connector import WorkspaceMemberPeer
from ..plane.owner_ingress import NativePrincipalResolver, _NAMESPACE
from ..plane.owner_workspace_jwks import WorkspaceKeyset
from ..plane.workspace_assertion import AssertionRefused, AssertionUnavailable, _canonical_32_bytes, _canonical_uuid, _origin
from ..plane.workspace_entry_assertion import ENROLLMENT_PATH, SHA256, ExpectedEntryTicket, verify_target_enrollment_ticket


def _peer_digest(peer):
    encoded = json.dumps([_NAMESPACE, peer.subject, peer.stable_node_id], separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


async def _observe_member(digest):
    resolver = NativePrincipalResolver(tailscale_binary=Path("/usr/bin/tailscale"),
                                       tailscale_socket=Path("/var/run/tailscale/tailscaled.sock"))
    async def official_status():
        await resolver._realm()
        status = await resolver._command("status", "--json", "--peers=true")
        await resolver._realm()
        return status

    status = await resolver._bounded(official_status)
    peers = status.get("Peer")
    if status.get("BackendState") != "Running" or type(peers) is not dict:
        raise AccessDenied("workspace_target_enrollment_unavailable")
    matched = []
    for row in peers.values():
        if (type(row) is not dict or type(row.get("UserID")) is not int or row.get("Tags", []) != []
                or row.get("Expired", False) is not False):
            continue
        try:
            peer = WorkspaceMemberPeer(str(row["UserID"]), row.get("ID"))
        except ValueError:
            continue
        if _peer_digest(peer) == digest:
            matched.append((peer, row.get("TailscaleIPs")))
    if len(matched) != 1:
        raise AccessDenied("workspace_target_enrollment_unavailable")
    peer, addresses = matched[0]
    if (type(addresses) is not list or not 1 <= len(addresses) <= 32
            or any(type(address) is not str or "%" in address for address in addresses)):
        raise AccessDenied("workspace_target_enrollment_unavailable")
    address = min(map(ip_address, addresses), key=lambda ip: (ip.version, int(ip)))
    if await resolver.workspace_member(address) != peer:
        raise AccessDenied("workspace_target_enrollment_unavailable")
    return peer


async def _proof(ticket, expected, target):
    keys = await WorkspaceKeyset(expected.issuer).get(ticket)
    return verify_target_enrollment_ticket(ticket, keys, expected=expected, target=target)


# Exclude the legacy Tailscale zone and common local namespaces from managed HTTPS.
_PRIVATE_SUFFIXES = ("ts.net", "home.arpa", "local", "localhost", "localdomain", "internal", "lan", "onion")


def _target_enrollment_origin(entry_origin, reserved_origins):
    """Check audience shape before issuer verification, without using it to dial."""
    if not _origin(entry_origin, False):
        return False
    url = urlsplit(entry_origin)
    host = url.hostname
    if url.port == 8443 and host.endswith(".ts.net"):
        return True
    return (url.port is None and len(host) <= 253 and "." in host
            and host.rsplit(".", 1)[-1][0].isalpha()
            and not any(host == suffix or host.endswith("." + suffix) for suffix in _PRIVATE_SUFFIXES)
            and all(host != urlsplit(origin).hostname for origin in reserved_origins))


def _scope(workspace, reference, ticket, binding, origin):
    import jwt

    hints = jwt.decode(ticket, options={"verify_signature": False})
    audience = hints.get("aud")
    if type(audience) is not str or not audience.endswith(ENROLLMENT_PATH):
        raise AccessDenied("workspace_target_enrollment_unavailable")
    entry_origin = audience.removesuffix(ENROLLMENT_PATH)
    if not _target_enrollment_origin(entry_origin, (binding.issuer, binding.operational_origin, origin)):
        raise AccessDenied("workspace_target_enrollment_unavailable")
    expected = ExpectedEntryTicket(**workspace, reference_id=reference["id"], revision=reference["revision"],
        operational_origin=binding.operational_origin, entry_origin=entry_origin)
    target = {key: hints.get(key) for key in
              ("attachment_id", "attachment_generation", "native_peer_sha256", "context_generation")}
    if (not all(_canonical_uuid(target[key]) for key in ("attachment_id", "attachment_generation", "context_generation"))
            or type(target["native_peer_sha256"]) is not str or not SHA256.fullmatch(target["native_peer_sha256"])):
        raise AccessDenied("workspace_target_enrollment_unavailable")
    target.update(private_origin=origin, host_uid=binding.owner.host_uid,
                  binding_generation=binding.generation, binding_revision=binding.revision)
    return expected, target


def inspect_target(store, workspace, profile):
    from .owner_stdio import StdioRefused

    try:
        binding, _ = store.connected().connector.current(workspace, include_ungranted=True)
        if binding is None or not _origin(profile.origin(), False):
            raise AccessDenied("workspace_target_enrollment_unavailable")
    except (AccessDenied, AccessUnavailable, OSError, ValueError):
        raise StdioRefused("workspace_target_enrollment_unavailable") from None
    return {"state": "workspace_target_candidate", "host_uid": binding.owner.host_uid,
            "binding_generation": binding.generation, "binding_revision": binding.revision}


def enroll_target(store, channel, workspace, reference, enrollment, profile):
    from .owner_stdio import StdioRefused
    import jwt

    connector = store.connected().connector
    try:
        binding, grant = connector.current(workspace, include_ungranted=True)
        if binding is None or (grant is not None and type(grant.peer) is not WorkspaceMemberPeer):
            raise AccessDenied("workspace_target_enrollment_unavailable")
        origin = profile.origin()
        ticket, response = enrollment["ticket"], enrollment["response"]
        expected, target = _scope(workspace, reference, ticket, binding, origin)
        proof = asyncio.run(_proof(ticket, expected, target))
        if (not _canonical_32_bytes(response) or not hmac.compare_digest(
                hashlib.sha256(base64.urlsafe_b64decode(response + "=")).hexdigest(), proof.response_sha256)):
            raise AccessDenied("workspace_target_enrollment_unavailable")
        peer = asyncio.run(_observe_member(target["native_peer_sha256"]))
        if grant is not None and grant.peer != peer:
            raise AccessDenied("workspace_target_enrollment_unavailable")
        channel.approve("enable_workspace_target_enrollment", {
            "workspace": workspace, "reference": reference, **target,
        }, expires_at=proof.expires_at)
        channel.check_cancel()
        if profile.origin() != origin or asyncio.run(_observe_member(target["native_peer_sha256"])) != peer:
            raise AccessDenied("workspace_target_enrollment_unavailable")
        connector.stage_enrollment(grant, binding, first_peer=peer if grant is None else None,
            ticket_sha256=hashlib.sha256(ticket.encode("ascii")).hexdigest(), response=response,
            expires_at=proof.expires_at)
    except (AccessDenied, AccessUnavailable, AssertionRefused, AssertionUnavailable, jwt.PyJWTError,
            OSError, TimeoutError, ValueError, TypeError, KeyError):
        raise StdioRefused("workspace_target_enrollment_unavailable") from None
    return {"state": "workspace_target_enrollment_staged"}
