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
        raise AccessDenied()
    return job.get("workspace_issuer"), job.get("workspace_origin"), native + ":8443"


def inspect_attachment(workspace, profile):
    """Send a native origin witness over the authenticated private guide."""
    from .owner_stdio import StdioRefused
    from ..plane.workspace_assertion import _origin

    try:
        issuer, operational, entry = _carrier_origins(profile)
        if workspace["issuer"] != issuer or not all(_origin(x, False) for x in (issuer, operational, entry)):
            raise AccessDenied()
    except (AccessDenied, AccessUnavailable, OSError, ValueError):
        raise StdioRefused("workspace_attachment_unavailable") from None
    return {"state": "workspace_attachment_candidate", "origin": entry}


def _candidate(workspace, ticket, origins):
    import jwt

    if type(ticket) is not str or not ticket.isascii() or not 1 <= len(ticket) <= 8192:
        raise AccessDenied()
    try:
        claims = jwt.decode(ticket, options={"verify_signature": False})
    except (jwt.PyJWTError, RecursionError):
        raise AccessDenied() from None
    issuer, operational, entry = origins
    if workspace["issuer"] != issuer:
        raise AccessDenied()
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
            raise AccessDenied()
        origins = _carrier_origins(profile)
        ticket, response = attachment["ticket"], attachment["response"]
        expected = _candidate(workspace, ticket, origins)
        proof = verify_attachment_ticket(ticket, _keys(expected.issuer, ticket), expected=expected)
        if (not _canonical_32_bytes(response) or not hmac.compare_digest(
                hashlib.sha256(base64.urlsafe_b64decode(response + "=")).hexdigest(), proof.response_sha256)):
            raise AccessDenied()
        directory.mkdir(mode=0o700, exist_ok=True)
        parent = _private_directory(directory)
        with _listener_lease(receipt, parent):
            if os.path.lexists(directory / "withdrawal.json"):
                raise StdioRefused("workspace_attachment_withdrawal_unknown")
            identity = asdict(expected)
            if os.path.lexists(claim) and _json(claim) != identity:
                raise AccessDenied()
            scope = {**workspace, "attachment_id": expected.attachment_id,
                     "attachment_generation": expected.attachment_generation,
                     "previous_attachment_generation": expected.previous_attachment_generation, "entry_origin": expected.entry_origin}

            def require_current():
                if (_private_directory(directory) != parent or _carrier_origins(profile) != origins or time.time() >= proof.expires_at):
                    raise AccessDenied()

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
                raise AccessDenied()

            user, node = observe_connector(carrier=True)
            binding = {"workspace": identity, "native_user_id": user, "stable_node_id": node}
            digest = hashlib.sha256(ticket.encode("ascii")).hexdigest()
            if os.path.lexists(receipt):
                previous = _json(receipt)
                if type(previous) is not dict or previous.get("binding") != binding:
                    raise AccessDenied()
                if previous.get("ticket_sha256") == digest and previous.get("response") == response:
                    return {"state": "workspace_attachment_staged"}
                if type(previous.get("expires_at")) is not int or previous["expires_at"] > time.time():
                    raise AccessDenied()
            channel.approve("seal_workspace_attachment", {**scope, "native_user_id": user, "stable_node_id": node},
                            expires_at=proof.expires_at)
            channel.check_cancel()
            require_current()
            if observe_connector(carrier=True) != (user, node) or time.time() >= proof.expires_at:
                raise AccessDenied()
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


def _durable_unlink(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.unlink(path.name, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def _cleared(result):
    return (not result.node and not result.tagged and not result.pending
            and result.state in ("NeedsLogin", "NoState"))


def carrier_lifecycle(store, channel, workspace, selection, profile):
    """Retire only this carrier grant, or wake its existing provider profile."""
    from ..plane.owner_connector_observation import CONNECTOR_SOCKET, carrier_status, change_carrier
    from ..plane.owner_read_entry import AttachmentEntryConfig
    from ..plane.workspace_entry_preflight import PreflightRefused, inspect_workspace_entry
    from .owner_read_entry import _installed_config_paths, load_config
    from .owner_stdio import StdioRefused

    directory = store.root / "state/workspace-attachment"
    receipt = directory / "receipt.json"
    claim = directory / "claim.json"
    dispatched = directory / "withdrawal.json"
    action = selection["operation"]
    try:
        if profile.runtime is not None or directory.resolve() != directory:
            raise AccessDenied()
        issuer, plane, entry = _carrier_origins(profile)
        if issuer != workspace["issuer"]:
            raise AccessDenied()
        directory.mkdir(mode=0o700, exist_ok=True)
        parent = _private_directory(directory)
        with _listener_lease(receipt, parent):
            if os.path.lexists(dispatched):
                raise StdioRefused("workspace_attachment_withdrawal_unknown")
            config, pending = _installed_config_paths(store.root)
            def retained_grant():
                return os.path.lexists(store.path) and store.connected().connector.status() is not None

            def unpublished():
                return inspect_workspace_entry(CONNECTOR_SOCKET, absence_only=True)

            def exact_old_binding():
                recorded = _json(claim)
                retained = _json(receipt)
                match = {**workspace, "attachment_id": selection["attachment_id"],
                         "attachment_generation": selection["attachment_generation"],
                         "operational_origin": plane, "entry_origin": entry}
                if type(recorded) is not dict or not all(recorded.get(key) == value for key, value in match.items()):
                    raise AccessDenied()
                expected = ExpectedAttachment(**recorded)
                old = retained["binding"]
                if (old["workspace"] != recorded or load_config(config) !=
                        AttachmentEntryConfig(expected, str(CONNECTOR_SOCKET))):
                    raise AccessDenied()
                return expected, old["native_user_id"], old["stable_node_id"]

            def require_same(condition, observation):
                if (_private_directory(directory) != parent or _carrier_origins(profile) != (issuer, plane, entry)
                        or os.path.lexists(pending) or retained_grant() or condition() != observation):
                    raise AccessDenied()

            if action == "clear-trial":
                def ungranted():
                    if any(os.path.lexists(path) for path in (receipt, claim, config, dispatched)):
                        raise AccessDenied()
                    if not os.path.lexists(store.path):
                        raise AccessDenied()
                    binding, grant = store.connected().connector.current(workspace, include_ungranted=True)
                    if binding is None or grant is not None:
                        raise AccessDenied()
                    observed = carrier_status()
                    if (observed.node or not observed.tagged or not observed.pending
                            or observed.state not in ("NeedsLogin", "NeedsMachineAuth")
                            or observed.hostname != "claudlobby-workspace-connector"):
                        raise AccessDenied()
                    return binding, observed, unpublished()

                original = ungranted()
                scope = {**workspace, "entry_origin": entry, "binding_generation": original[0].generation}
                channel.approve("clear_ungranted_workspace_connector", scope)
                channel.check_cancel()
                require_same(ungranted, original)
                def mark_clear():
                    require_same(ungranted, original)
                    _persist(dispatched, {"operation": action, **scope})

                result = change_carrier(original[1], operation=action, before_dispatch=mark_clear)
                if not _cleared(result):
                    raise StdioRefused("workspace_attachment_withdrawal_unknown")
                _durable_unlink(dispatched)
                return {"state": "workspace_attachment_trial_cleared"}

            old = exact_old_binding()
            expected, user, node = old
            native = carrier_status()
            if native.tagged or (native.user, native.node) != (user, node):
                if action == "resume" and not native.tagged and native.state == "NeedsLogin" and not native.node:
                    return {"state": "workspace_attachment_renewal_required"}
                raise AccessDenied()
            if action == "resume":
                if native.expired or native.state == "NeedsLogin":
                    return {"state": "workspace_attachment_renewal_required"}
                if native.state == "Running":
                    if observe_connector(carrier=True) != (user, node):
                        raise AccessDenied()
                    return {"state": "workspace_attachment_connected"}
                if native.state in ("Starting", "NeedsMachineAuth"):
                    return {"state": "workspace_attachment_login_pending"}
                if native.state != "Stopped":
                    raise AccessDenied()
            publication = unpublished() if action == "withdraw" else None
            scope = {**workspace, "attachment_id": expected.attachment_id,
                     "attachment_generation": expected.attachment_generation, "entry_origin": entry,
                     "operational_origin": plane, "native_user_id": user, "stable_node_id": node}
            channel.approve("withdraw_workspace_attachment" if action == "withdraw" else "resume_workspace_attachment", scope)
            channel.check_cancel()
            require_same(lambda: (exact_old_binding(), carrier_status()), (old, native))
            def mark_dispatch():
                if retained_grant() or unpublished() != publication:
                    raise AccessDenied()
                _persist(dispatched, {"operation": action, **scope})

            result = change_carrier(native, operation=action,
                before_dispatch=mark_dispatch if action == "withdraw" else None)
            if action == "resume":
                if result.expired or result.state == "NeedsLogin":
                    return {"state": "workspace_attachment_renewal_required"}
                if (result.user, result.node) != (user, node) or result.tagged:
                    raise AccessDenied()
                if result.state == "Running" and observe_connector(carrier=True) == (user, node):
                    return {"state": "workspace_attachment_connected"}
                return {"state": "workspace_attachment_login_pending"}
            if not _cleared(result):
                raise StdioRefused("workspace_attachment_withdrawal_unknown")
            if exact_old_binding() != old:
                raise StdioRefused("workspace_attachment_withdrawal_unknown")
            for path in (config, receipt, claim, dispatched):
                _durable_unlink(path)
            return {"state": "workspace_attachment_withdrawn"}
    except (AccessDenied, AccessUnavailable, OwnerServerConfigurationError, PreflightRefused,
            OSError, TypeError, ValueError, KeyError):
        if os.path.lexists(dispatched):
            raise StdioRefused("workspace_attachment_withdrawal_unknown") from None
        raise StdioRefused("workspace_attachment_unavailable") from None
