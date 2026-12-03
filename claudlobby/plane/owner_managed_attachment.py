"""First consent on an operator-provisioned, single-workspace member."""
import asyncio
from dataclasses import asdict
import hashlib
import hmac
from time import monotonic, time
from urllib.parse import urlsplit

from starlette.responses import JSONResponse

from ..commands.owner_stdio import StdioRefused
from ..commands.owner_workspace_attachment import _candidate, _json, _persist
from ..preinstall.workspace_trial_units import CONNECTOR_STATE
from .owner_access import AccessDenied, AccessUnavailable
from .owner_connector_observation import CONNECTOR_SOCKET, _BINARY, carrier_status, connector_login_offer
from .owner_ingress import NativePrincipalResolver
from .owner_read_entry import (
    AttachmentEntryConfig, AttachmentReadEntry, TICKET_HEADER, _TicketDeadline, _verified_enrollment_response,
)
from .owner_server import OwnerServerConfigurationError, _listener_lease, _private_directory
from .owner_workspace_http import InvalidRequest, _header
from .owner_workspace_jwks import WorkspaceKeyset
from .workspace_assertion import AssertionRefused, AssertionUnavailable
from .workspace_entry_assertion import ENROLLMENT_PATH, ExpectedAttachment, verify_attachment_ticket
from .workspace_membership import native_membership

_DENIED = "workspace_attachment_denied"
_UNAVAILABLE = "workspace_attachment_unavailable"


def _digest(ticket):
    return hashlib.sha256(ticket.encode("ascii")).hexdigest()


async def _body(receive, length):
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            raise InvalidRequest
        body.extend(message.get("body", b"")[:length + 1])
        if len(body) > length:
            raise InvalidRequest
        if not message.get("more_body"):
            if len(body) != length:
                raise InvalidRequest
            return body


class _ManagedAttachmentRead(AttachmentReadEntry):
    def __init__(self, entry, expected):
        super().__init__(AttachmentEntryConfig(expected, entry.config.connector_socket), None)
        self.entry = entry

    def _attachment_record(self):
        # The outer entry checks custody before dispatch. Delegated handlers
        # re-read the receipt instead of holding a snapshot across issuer requests.
        state = self.entry.record()
        if (state is None or state["workspace"] != asdict(self.config.ticket)
                or state.get("invalidated") or not state.get("receipt")):
            raise AccessDenied(_DENIED)
        return state["receipt"]

    async def _current_member(self, record):
        try:
            binding = record["binding"]
            member = binding["native_user_id"], binding["stable_node_id"]
        except (KeyError, TypeError):
            raise AccessDenied(_DENIED) from None
        await asyncio.wait_for(self.entry.current_member(member), timeout=5)
        return member


class ManagedConsentEntry:
    def __init__(self, holder):
        self.holder = holder
        self.reader = None
        self.config = holder.config
        self.directory = CONNECTOR_STATE
        if self.directory.resolve() != self.directory:
            raise ValueError("managed consent state directory must be canonical")
        self.directory_identity = _private_directory(self.directory)
        self.path = self.directory / "managed-attachment.json"
        self.keys = WorkspaceKeyset(self.config.issuer)
        self.authority = urlsplit(self.config.entry_origin).netloc
        self._attempt = None
        self._attempt_expected = None

    def require_custody(self):
        try:
            self.holder.require_current()
        except (OSError, ValueError):
            raise AccessDenied(_DENIED) from None

    async def current_member(self, member, *, claim=None):
        def observe():
            status = carrier_status()
            if claim is not None:
                if claim["daemon"] != list(status.daemon):
                    raise AccessDenied(_DENIED)
                self._invalidate_changed_approval(claim, claim["approval_sha256"], status.pending_approval_sha256)
            return status

        self.require_custody()
        status = await asyncio.to_thread(observe)
        if (status.state != "Running" or status.tagged or status.expired
                or status.pending_approval_sha256 or (status.user, status.node) != member):
            raise AccessDenied(_DENIED)
        if not status.online:
            raise AccessUnavailable(_UNAVAILABLE)
        if claim is not None:
            resolver = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=CONNECTOR_SOCKET)
            await native_membership(resolver, member[1], CONNECTOR_SOCKET)
            latest = await asyncio.to_thread(observe)
            if latest != status:
                raise AccessDenied(_DENIED)
            # CarrierStatus equality excludes the volatile online flag.
            if not latest.online:
                raise AccessUnavailable(_UNAVAILABLE)
        self.require_custody()

    def record(self):
        try:
            if _private_directory(self.directory) != self.directory_identity:
                raise AccessDenied(_DENIED)
            state = _json(self.path)
            expected = ExpectedAttachment(**state["workspace"])
            if (any(getattr(expected, key) != value for key, value in self.config.workspace.items())
                    or (expected.issuer, expected.operational_origin, expected.entry_origin) != self.config.origins):
                raise AccessDenied(_DENIED)
            return state
        except FileNotFoundError:
            return None
        except (OwnerServerConfigurationError, StdioRefused, OSError, TypeError, ValueError, KeyError, RecursionError):
            raise AccessDenied(_DENIED) from None

    def _advance(self, expected, deadline, challenge):
        try:
            with _listener_lease(self.path, self.directory_identity):
                deadline.require_live()
                return self._locked_advance(asdict(expected), deadline, challenge)
        except (OSError, OwnerServerConfigurationError, AccessUnavailable, TimeoutError):
            return 503, {"state": "unavailable"}
        except (AccessDenied, AssertionRefused, ValueError, TypeError, KeyError):
            return 403, {"state": "denied"}

    def _stage(self, state, status, deadline, challenge):
        existing = state.get("receipt")
        if existing is not None:
            binding = existing["binding"]
            member = binding["native_user_id"], binding["stable_node_id"]
        else:
            if not state["approval_sha256"] or not status.user or not status.node:
                raise AccessDenied(_DENIED)
            member = status.user, status.node
        claim = state if existing is None else None
        asyncio.run(asyncio.wait_for(self.current_member(member, claim=claim), timeout=5))
        deadline.require_live()
        if existing is not None:
            if existing["ticket_sha256"] == challenge["ticket_sha256"]:
                return 200, {"state": "staged"}
            if existing["expires_at"] > time():
                return 200, {"state": "pending"}
        binding = {"workspace": state["workspace"], "native_user_id": member[0], "stable_node_id": member[1]}
        _persist(self.path, {**state, "receipt": {"binding": binding, **challenge}})
        return 200, {"state": "staged"}

    def _invalidate_changed_approval(self, state, witness, *observations):
        if witness and any(digest and not hmac.compare_digest(witness, digest) for digest in observations):
            _persist(self.path, {**state, "invalidated": True})
            raise AccessDenied(_DENIED)

    def _locked_advance(self, workspace, deadline, challenge):
        state = self.record()
        if state is not None and (state["workspace"] != workspace or state.get("invalidated")):
            raise AccessDenied(_DENIED)
        self.require_custody()
        status = carrier_status()
        if state is not None and not state.get("receipt") and state["daemon"] == list(status.daemon):
            self._invalidate_changed_approval(state, state["approval_sha256"], status.pending_approval_sha256)
        if status.tagged or status.expired:
            raise AccessDenied(_DENIED)
        started_offer = None
        if state is None:
            if (status.state not in {"NoState", "NeedsLogin"} or status.user or status.node
                    or status.pending_approval_sha256):
                raise AccessDenied(_DENIED)

            def claim(identity):
                self.require_custody()
                if identity != status.daemon or _private_directory(self.directory) != self.directory_identity:
                    raise AccessDenied(_DENIED)
                deadline.require_live()
                _persist(self.path, {"workspace": workspace, "daemon": list(identity),
                                     "approval_sha256": None})

            # A claim is flushed inside the native start boundary. If the start's
            # effect is unknown, a later request may observe it but cannot retry it.
            started_offer = connector_login_offer(start=True, carrier=True, before_start=claim)
            state = self.record()
            if state is None:
                raise AccessDenied(_DENIED)
            status = carrier_status()

        if state.get("receipt") is not None:
            return self._stage(state, status, deadline, challenge)
        if state["daemon"] != list(status.daemon):
            raise AccessDenied(_DENIED)
        if status.state == "Running":
            return self._stage(state, status, deadline, challenge)
        disposition, approval = started_offer or connector_login_offer(carrier=True)
        latest = carrier_status()
        if latest.daemon != status.daemon:
            raise AccessDenied(_DENIED)
        digest = _digest(approval) if disposition == "approval" and approval is not None else None
        witness = digest if started_offer is not None else state["approval_sha256"]
        self._invalidate_changed_approval(state, witness, digest, status.pending_approval_sha256,
                                          latest.pending_approval_sha256)
        if latest.tagged or latest.expired:
            raise AccessDenied(_DENIED)
        deadline.require_live()
        if digest is not None:
            if not hmac.compare_digest(latest.pending_approval_sha256 or "", digest):
                raise AccessDenied(_DENIED)
            if started_offer is not None:
                _persist(self.path, {**state, "approval_sha256": digest})
            elif not state["approval_sha256"]:
                raise AccessDenied(_DENIED)
            return 200, {"state": "approval", "approval_url": approval}
        if disposition == "pending" and latest.state in {"Starting", "NeedsMachineAuth"}:
            return 200, {"state": "pending"}
        raise AccessUnavailable(_UNAVAILABLE)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                else:
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] not in {"http", "websocket"}:
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        try:
            length = _header(scope, b"content-length")
            if scope["path"] == ENROLLMENT_PATH and length not in (None, "0"):
                status, data = await self._enroll(scope, receive, length)
            else:
                self.require_custody()
                if self.reader is None:
                    state = self.record()
                    if state is None or state.get("invalidated") or not state.get("receipt"):
                        raise AccessDenied(_DENIED)
                    self.reader = _ManagedAttachmentRead(self, ExpectedAttachment(**state["workspace"]))
                return await self.reader(scope, receive, send)
        except (AccessDenied, AssertionRefused, InvalidRequest, ValueError, RecursionError):
            status, data = 403, {"state": "denied"}
        except (AccessUnavailable, AssertionUnavailable, TimeoutError):
            status, data = 503, {"state": "unavailable"}
        await JSONResponse(data, status, headers={"Cache-Control": "private, no-store"})(scope, receive, send)

    async def _enroll(self, scope, receive, length):
        admitted_mono, admitted_wall = monotonic(), time()
        if (scope["method"] != "POST" or scope.get("query_string")
                or scope.get("raw_path", ENROLLMENT_PATH.encode()) != ENROLLMENT_PATH.encode()
                or _header(scope, b"host") != self.authority
                or _header(scope, b"origin") != self.config.issuer
                or _header(scope, b"content-type") != "application/json"
                or not length.isdecimal() or len(length) > 3 or not 0 < int(length) <= 128
                or any(_header(scope, name) is not None for name in (
                    b"authorization", b"cookie", b"transfer-encoding", b"content-encoding",
                    b"last-event-id", b"x-claudlobby-owner"))):
            raise AccessDenied(_DENIED)
        ticket = _header(scope, TICKET_HEADER)
        expected = _candidate(self.config.workspace, ticket, self.config.origins)
        proof = verify_attachment_ticket(ticket, await self.keys.get(ticket), expected=expected)
        deadline = _TicketDeadline(proof.expires_at, admitted_mono + proof.expires_at - admitted_wall)
        body = bytes(await asyncio.wait_for(_body(receive, int(length)), timeout=2))
        try:
            response = _verified_enrollment_response(body, proof.response_sha256)
        except AssertionUnavailable:
            raise AssertionRefused() from None
        deadline.require_live()

        digest = _digest(ticket)
        if self._attempt is not None and not self._attempt.done():
            if self._attempt_expected != expected:
                raise AccessDenied(_DENIED)
            # A second valid ticket for the same binding can poll.
            if self._attempt_digest != digest:
                return 200, {"state": "pending"}
        else:
            self._attempt_expected = expected
            self._attempt_digest = digest
            challenge = {**response, "ticket_sha256": digest, "expires_at": proof.expires_at}
            self._attempt = asyncio.create_task(asyncio.to_thread(self._advance, expected, deadline, challenge))
        try:
            return await asyncio.wait_for(asyncio.shield(self._attempt), timeout=3)
        except TimeoutError:
            return 200, {"state": "pending"}
