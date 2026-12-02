"""Private workspace carrier setup, independent of every target host grant."""
from dataclasses import asdict
import asyncio
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import time

from ..plane.owner_access import AccessDenied, AccessUnavailable
from ..plane.owner_connector_observation import connector_login_offer, observe_connector
from ..plane.owner_server import OwnerServerConfigurationError, _listener_lease, _private_directory
from ..plane.owner_workspace_jwks import WorkspaceKeyset
from ..plane.workspace_assertion import AssertionRefused, AssertionUnavailable, _canonical_32_bytes, _unique_object
from ..plane.workspace_entry_assertion import ExpectedAttachment, verify_attachment_ticket
from .owner_setup_consent import _private_file


def _json(path):
    return json.loads(_private_file(path, read=True), object_pairs_hook=_unique_object)


def _keys(issuer, ticket):
    async def load():
        return await WorkspaceKeyset(issuer).get(ticket)

    return asyncio.run(load())


def _carrier_origins(profile):
    from ..config import load_host_jobs

    job = load_host_jobs().get("plane-owner")
    native = profile.origin()
    if (type(job) is not dict or job.get("enroll") is not True or job.get("unit") != "service"
            or job.get("script") != "$CLAUDLOBBY_CLI" or job.get("origin") != native):
        raise AccessDenied("workspace_attachment_unavailable")
    return job.get("workspace_issuer"), job.get("workspace_origin"), native + ":8443"


def inspect_attachment(workspace, profile):
    """Send a native origin witness over the authenticated private guide."""
    from .owner_stdio import StdioRefused
    from ..plane.workspace_assertion import _origin

    try:
        issuer, operational, entry = _carrier_origins(profile)
        if workspace["issuer"] != issuer or not all(_origin(x, False) for x in (issuer, operational, entry)):
            raise AccessDenied("workspace_attachment_unavailable")
    except (AccessDenied, AccessUnavailable, OSError, ValueError):
        raise StdioRefused("workspace_attachment_unavailable") from None
    return {"state": "workspace_attachment_candidate", "origin": entry}


def _candidate(workspace, ticket, origins):
    import jwt

    if type(ticket) is not str or not ticket.isascii() or not 1 <= len(ticket) <= 8192:
        raise AccessDenied("workspace_attachment_unavailable")
    try:
        claims = jwt.decode(ticket, options={"verify_signature": False})
    except (jwt.PyJWTError, RecursionError):
        raise AccessDenied("workspace_attachment_unavailable") from None
    issuer, operational, entry = origins
    if workspace["issuer"] != issuer:
        raise AccessDenied("workspace_attachment_unavailable")
    return ExpectedAttachment(issuer, workspace["subject"], workspace["workspace_id"],
        claims.get("attachment_id"), claims.get("attachment_generation"), claims.get("previous_attachment_generation"), operational, entry)


def _persist(path, record):
    # The writer holds the carrier lease, and the previous private file was
    # checked before approval. Publish a fully flushed inode at the same path.
    with tempfile.NamedTemporaryFile(mode="wb", prefix=".receipt-", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def prepare_attachment(root, channel, workspace, attachment, profile):
    """Admit only the installed carrier's preconfigured workspace generation."""
    from .owner_stdio import StdioRefused

    directory = root / "state/workspace-attachment"
    receipt = directory / "receipt.json"
    claim = directory / "claim.json"
    try:
        if profile.runtime is not None or directory.resolve() != directory:
            raise AccessDenied("workspace_attachment_unavailable")
        origins = _carrier_origins(profile)
        ticket, response = attachment["ticket"], attachment["response"]
        expected = _candidate(workspace, ticket, origins)
        proof = verify_attachment_ticket(ticket, _keys(expected.issuer, ticket), expected=expected)
        if (not _canonical_32_bytes(response) or not hmac.compare_digest(
                hashlib.sha256(base64.urlsafe_b64decode(response + "=")).hexdigest(), proof.response_sha256)):
            raise AccessDenied("workspace_attachment_unavailable")
        directory.mkdir(mode=0o700, exist_ok=True)
        parent = _private_directory(directory)
        with _listener_lease(receipt, parent):
            identity = asdict(expected)
            if os.path.lexists(claim) and _json(claim) != identity:
                raise AccessDenied("workspace_attachment_unavailable")
            scope = {**workspace, "attachment_id": expected.attachment_id,
                     "attachment_generation": expected.attachment_generation,
                     "previous_attachment_generation": expected.previous_attachment_generation, "entry_origin": expected.entry_origin}

            def require_current():
                if (_private_directory(directory) != parent or _carrier_origins(profile) != origins or time.time() >= proof.expires_at):
                    raise AccessDenied("workspace_attachment_unavailable")

            state, url = connector_login_offer(carrier=True)
            if state == "new":
                channel.approve("start_workspace_attachment_login", scope, expires_at=proof.expires_at)
                channel.check_cancel()
                require_current()
                if not os.path.lexists(claim):
                    _persist(claim, identity)
                state, url = connector_login_offer(start=True, carrier=True)
            require_current()
            if state == "approval":
                return {"state": "workspace_attachment_login_required", "approval_url": url}
            if state == "pending":
                return {"state": "workspace_attachment_login_pending"}
            if state != "ready":
                raise AccessDenied("workspace_attachment_unavailable")

            user, node = observe_connector(carrier=True)
            binding = {"workspace": identity, "native_user_id": user, "stable_node_id": node}
            digest = hashlib.sha256(ticket.encode("ascii")).hexdigest()
            if os.path.lexists(receipt):
                previous = _json(receipt)
                if type(previous) is not dict or previous.get("binding") != binding:
                    raise AccessDenied("workspace_attachment_unavailable")
                if previous.get("ticket_sha256") == digest and previous.get("response") == response:
                    return {"state": "workspace_attachment_staged"}
                if type(previous.get("expires_at")) is not int or previous["expires_at"] > time.time():
                    raise AccessDenied("workspace_attachment_unavailable")
            channel.approve("seal_workspace_attachment", {**scope, "native_user_id": user, "stable_node_id": node},
                            expires_at=proof.expires_at)
            channel.check_cancel()
            require_current()
            if observe_connector(carrier=True) != (user, node) or time.time() >= proof.expires_at:
                raise AccessDenied("workspace_attachment_unavailable")
            if not os.path.lexists(claim):
                _persist(claim, identity)
            from .owner_read_entry import persist_installed_config
            from ..plane.owner_read_entry import AttachmentEntryConfig
            from ..plane.owner_connector_observation import CONNECTOR_SOCKET

            persist_installed_config(root, AttachmentEntryConfig(expected, str(CONNECTOR_SOCKET)))
            _persist(receipt, {"binding": binding, "ticket_sha256": digest,
                               "response": response, "expires_at": proof.expires_at})
            return {"state": "workspace_attachment_staged"}
    except (AccessDenied, AccessUnavailable, AssertionRefused, AssertionUnavailable,
            OwnerServerConfigurationError, OSError, TypeError, ValueError, KeyError):
        raise StdioRefused("workspace_attachment_unavailable") from None
