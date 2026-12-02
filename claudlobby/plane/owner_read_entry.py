"""Separate website-authenticated read entry for one approved private host."""

from dataclasses import asdict, dataclass
import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import anyio
import httpx
from starlette.responses import JSONResponse, Response, StreamingResponse

from .owner_access import AccessDenied, AccessUnavailable
from .owner_connected_http import (
    BINDING_PRECONDITION, ENROLLMENT_ACTION, PREFIX, ConnectedReadHTTP, _token, _validate_issue_payload,
)
from .owner_workspace_http import InvalidRequest, _header, _json
from .owner_workspace_jwks import WorkspaceKeyset
from .workspace_assertion import (
    AssertionRefused, AssertionUnavailable, _HOST, _canonical_32_bytes, _canonical_uuid, _origin, _unique_object,
)
from .workspace_membership import PATH as MEMBERSHIP_PATH, Attachment, WorkspaceMembership
from .workspace_entry_assertion import (
    ENROLLMENT_PATH, ExpectedEntryTicket, verify_entry_enrollment_ticket, verify_entry_ticket,
)

TICKET_HEADER = b"x-claudlobby-workspace-access"
_MAX_DATA_BYTES = 8 * 1024 * 1024
_MAX_QUERY_BYTES = 65536
_SEND_CHUNK_BYTES = 65536
_LIFECYCLE = {"challenge": "POST", "issue": "POST", "status": "GET", "logout": "POST"}


@dataclass(frozen=True)
class WorkspaceReadEntryConfig:
    ticket: ExpectedEntryTicket
    private_origin: str
    host_uid: str
    binding_generation: str
    connector_socket: str | None = None

    def __post_init__(self):
        if self.connector_socket is not None and (not isinstance(self.connector_socket, str)
                or not Path(self.connector_socket).is_absolute() or "\x00" in self.connector_socket):
            raise ValueError("dedicated connector socket requires an absolute path")
        if (_origin(self.private_origin, False)
                and urlsplit(self.private_origin).hostname.endswith(".ts.net")
                and len({self.private_origin, self.ticket.entry_origin,
                         self.ticket.issuer, self.ticket.operational_origin}) == 4
                and isinstance(self.host_uid, str) and _HOST.fullmatch(self.host_uid)
                and _canonical_uuid(self.binding_generation)):
            return
        raise ValueError("entry requires an exact separate private tailnet origin and current host binding")

    @property
    def binding(self):
        return f"{self.host_uid}:{self.binding_generation}:{self.ticket.subject}:{self.ticket.workspace_id}"


@dataclass(frozen=True)
class _TicketDeadline:
    expires_at: int
    monotonic_deadline: float

    def remaining(self):
        # A forward wall-clock correction may shorten the valid interval.
        # A backwards correction cannot extend the admission-time deadline.
        return min(self.expires_at - time.time(), self.monotonic_deadline - monotonic())

    def require_live(self):
        remaining = self.remaining()
        if remaining <= 0:
            raise AssertionRefused()
        return remaining


@dataclass(frozen=True)
class _EnrollmentExchange:
    ticket_sha256: str
    response_sha256: str


@dataclass(frozen=True)
class _Route:
    action: str
    method: str
    forwarded_headers: dict[str, str]

    @property
    def stream(self):
        return self.action == "read/stream" and self.method == "GET"

    @property
    def lifecycle(self):
        return self.action in _LIFECYCLE


def _route(scope):
    path = scope["path"]
    query = scope.get("query_string", b"")
    if (not path.startswith(PREFIX) or scope.get("raw_path", path.encode()) != path.encode()
            or len(query) > _MAX_QUERY_BYTES):
        raise InvalidRequest
    action = path[len(PREFIX):]
    requested = scope["method"]
    preflight = requested == "OPTIONS"
    if preflight:
        requested = _header(scope, b"access-control-request-method")
    if action.startswith("read/"):
        ConnectedReadHTTP._read_route(scope, action[5:])
        if requested not in {"GET", "HEAD"}:
            raise InvalidRequest
    elif action not in _LIFECYCLE or _LIFECYCLE[action] != requested or query:
        raise InvalidRequest
    forwarded = {}
    client_headers = {TICKET_HEADER.decode()}
    if requested == "POST":
        client_headers.update({"content-type", "x-claudlobby-owner"})
        if not preflight and (_header(scope, b"x-claudlobby-owner") != "1"
                or (_header(scope, b"content-type") or "").split(";", 1)[0].lower() != "application/json"):
            raise AccessDenied("workspace_entry_denied")
        forwarded.update({"Content-Type": "application/json", "X-Claudlobby-Owner": "1"})
    if action not in {"challenge", "issue"}:
        client_headers.add("authorization")
        if not preflight:
            forwarded["Authorization"] = "Bearer " + _token(scope)
    elif _header(scope, b"authorization") is not None:
        raise AccessDenied("workspace_entry_denied")
    event_id = _header(scope, b"last-event-id")
    if preflight:
        fields = (_header(scope, b"access-control-request-headers") or "").lower().split(",")
        requested_headers = {field.strip() for field in fields}
        if action == "read/stream" and requested == "GET" and "last-event-id" in requested_headers:
            client_headers.add("last-event-id")
        if len(fields) != len(requested_headers) or requested_headers != client_headers:
            raise AccessDenied("workspace_entry_denied")
        forwarded = {"Access-Control-Allow-Headers": ", ".join(sorted(client_headers)),
                     "Access-Control-Allow-Methods": requested}
    elif event_id is not None:
        if (action != "read/stream" or requested != "GET"
                or not re.fullmatch(r"0|[1-9][0-9]{0,15}", event_id) or int(event_id) >= 2**53):
            raise InvalidRequest
        forwarded["Last-Event-ID"] = event_id
    return _Route(action, requested, forwarded)


def _enrollment_route(scope):
    if (scope["method"] != "POST" or scope.get("query_string")
            or scope.get("raw_path", ENROLLMENT_PATH.encode()) != ENROLLMENT_PATH.encode()
            or _header(scope, b"content-length") not in (None, "0")):
        raise InvalidRequest
    if any(_header(scope, name) is not None for name in
           (b"authorization", b"content-type", b"content-encoding", b"last-event-id", b"x-claudlobby-owner")):
        raise AccessDenied("workspace_entry_denied")
    return _Route(ENROLLMENT_ACTION, "POST", {"Content-Type": "application/json", "X-Claudlobby-Owner": "1"})


async def _require_empty_body(receive):
    while True:
        message = await receive()
        if message["type"] != "http.request" or message.get("body"):
            raise InvalidRequest
        if not message.get("more_body"):
            return


def _verified_enrollment_response(body, expected_sha256):
    try:
        fields = json.loads(body, object_pairs_hook=_unique_object)
        if not isinstance(fields, dict) or set(fields) != {"response"} or not _canonical_32_bytes(fields["response"]):
            raise ValueError
        response = fields["response"]
        digest = hashlib.sha256(base64.urlsafe_b64decode(response + "=")).hexdigest()
        if not hmac.compare_digest(digest, expected_sha256):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise AssertionUnavailable() from None
    return {"response": response}


class WorkspaceReadAdmission:
    _allows_enrollment = False
    _membership = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        if scope["path"] == MEMBERSHIP_PATH:
            if self._membership is None:
                await Response(status_code=404, headers={"Cache-Control": "private, no-store"})(scope, receive, send)
            else:
                await self._membership(scope, receive, send)
            return
        if scope["method"] == "HEAD":
            downstream = send
            async def send(message):
                if message["type"] == "http.response.body":
                    message = {**message, "body": b""}
                await downstream(message)
        headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                   "Vary": "Origin", "X-Content-Type-Options": "nosniff"}
        enrollment = self._allows_enrollment and scope["path"] == ENROLLMENT_PATH
        origin = self.issuer if enrollment else self.operational_origin
        try:
            if (_header(scope, b"host") != self.authority
                    or _header(scope, b"origin") != origin
                    or _header(scope, b"cookie") is not None
                    or _header(scope, BINDING_PRECONDITION) is not None):
                raise AccessDenied("workspace_entry_denied")
            if not enrollment:
                headers["Access-Control-Allow-Origin"] = origin
            ticket = _header(scope, TICKET_HEADER)
            preflight = not enrollment and scope["method"] == "OPTIONS"
            if preflight:
                if ticket is not None or _header(scope, b"authorization") is not None:
                    raise AccessDenied("workspace_entry_denied")
            elif (not ticket or len(ticket) > 8192
                  or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", ticket)):
                raise AccessDenied("workspace_entry_denied")
            route = _enrollment_route(scope) if enrollment else _route(scope)
            if preflight:
                headers["Vary"] += ", Access-Control-Request-Method, Access-Control-Request-Headers"
                await Response(status_code=204, headers={**headers, **route.forwarded_headers})(scope, receive, send)
                return
            if self._active[route.stream] >= (4 if route.stream else 8):
                raise AssertionUnavailable()
            self._active[route.stream] += 1
            try:
                await self._serve(scope, receive, send, route, headers, ticket, enrollment)
            finally:
                self._active[route.stream] -= 1
        except (AccessDenied, AssertionRefused):
            body, status = {"state": "denied"}, 403
        except InvalidRequest:
            body, status = {"state": "invalid_request"}, 400
        except (AssertionUnavailable, httpx.HTTPError, TimeoutError, asyncio.TimeoutError):
            body, status = {"state": "unavailable"}, 503
        else:
            return
        await JSONResponse(body, status, headers=headers)(scope, receive, send)


class WorkspaceReadEntry(WorkspaceReadAdmission):
    """Authenticate each request before HTTPS relay to the one configured host."""

    _allows_enrollment = True

    def __init__(self, config, *, upstream_transport=None, membership=None):
        self.config = config
        if membership is not None:
            self._check_membership(config, membership)
        self._membership = membership
        self.keys = WorkspaceKeyset(config.ticket.issuer)
        self.authority = urlsplit(config.ticket.entry_origin).netloc
        self.issuer = config.ticket.issuer
        self.operational_origin = config.ticket.operational_origin
        if config.connector_socket is not None and upstream_transport is None:
            from .owner_entry_dial import ConnectorTransport
            upstream_transport = ConnectorTransport(config.connector_socket, config.private_origin)
        self.client = httpx.AsyncClient(verify=True, trust_env=False, follow_redirects=False,
            transport=upstream_transport, timeout=httpx.Timeout(15, connect=3),
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=0))
        self._active = {False: 0, True: 0}

    @staticmethod
    def _check_membership(config, membership):
        # An independently verified local attachment must bind to this
        # listener's own workspace, owner, origins and dedicated daemon.
        ticket = config.ticket
        if (type(membership) is not WorkspaceMembership or config.connector_socket is None
                or membership.daemon_socket != Path(config.connector_socket)):
            raise ValueError("workspace membership does not match the configured read entry")
        attached = membership.attachment
        if (attached.issuer, attached.subject, attached.workspace_id, attached.service_origin) != (
                ticket.issuer, ticket.subject, ticket.workspace_id, ticket.entry_origin):
            raise ValueError("workspace membership does not match the configured read entry")

    async def _lifespan(self, receive, send):
        message = await receive()
        if message["type"] != "lifespan.startup":
            return
        await send({"type": "lifespan.startup.complete"})
        message = await receive()
        if message["type"] == "lifespan.shutdown":
            await self.client.aclose()
            await send({"type": "lifespan.shutdown.complete"})

    async def _frames(self, response, ticket_deadline):
        pending = bytearray()
        chunks = response.aiter_raw()
        scanned = 0
        while (remaining := ticket_deadline.remaining()) > 0:
            try:
                chunk = await asyncio.wait_for(anext(chunks), timeout=remaining)
            except (StopAsyncIteration, httpx.HTTPError, asyncio.TimeoutError):
                return
            pending.extend(chunk)
            while (boundary := pending.find(b"\n\n", scanned)) >= 0:
                end = boundary + 2
                if end > _MAX_DATA_BYTES or ticket_deadline.remaining() <= 0:
                    return
                yield bytes(pending[:end])
                del pending[:end]
                scanned = 0
            scanned = max(0, len(pending) - 1)
            if len(pending) > _MAX_DATA_BYTES:
                return

    async def _relay(self, scope, receive, send, route, response_headers, ticket_deadline, *,
                     enrollment=None, check_current=None, binding_revision=None):
        forwarded = route.forwarded_headers
        forwarded.update({"Origin": self.config.ticket.operational_origin,
            "Accept-Encoding": "identity", BINDING_PRECONDITION.decode(): self.config.binding})
        path = PREFIX + ENROLLMENT_ACTION if enrollment is not None else scope["path"]
        url = httpx.URL(self.config.private_origin + path).copy_with(query=scope.get("query_string") or None)
        response = None
        outgoing = None
        started = False

        async def send_live(message):
            nonlocal started
            body = message.get("body", b"")
            if not route.stream and len(body) > _SEND_CHUNK_BYTES:
                # Let the server apply transport backpressure between chunks.
                for offset in range(0, len(body), _SEND_CHUNK_BYTES):
                    end = offset + _SEND_CHUNK_BYTES
                    with anyio.fail_after(ticket_deadline.require_live()):
                        await send({"type": "http.response.body", "body": body[offset:end],
                                    "more_body": end < len(body)})
                return
            if route.stream and message["type"] == "http.response.body" and not message.get("body"):
                # Closing an expired stream sends no authenticated bytes.
                if not message.get("more_body"):
                    with anyio.move_on_after(2):
                        await send(message)
                return
            remaining = ticket_deadline.require_live()
            if message["type"] == "http.response.start":
                started = True
            with anyio.fail_after(remaining):
                await send(message)

        try:
            relay_budget = min(ticket_deadline.require_live(), 35 if route.action == "issue" else 15)
            with anyio.fail_after(relay_budget):
                content = None
                if enrollment is not None:
                    await asyncio.wait_for(_require_empty_body(receive), timeout=5)
                    content = json.dumps({"ticket_sha256": enrollment.ticket_sha256}).encode("ascii")
                elif route.method == "POST":
                    limit = 16384 if route.action == "issue" else 1024
                    payload = await asyncio.wait_for(_json(receive, limit), timeout=5)
                    if route.action == "issue":
                        _validate_issue_payload(payload, connector=True)
                    elif payload:
                        raise InvalidRequest
                    content = json.dumps(payload, ensure_ascii=True).encode()
                    if len(content) > limit:
                        raise InvalidRequest
                timeout = min(relay_budget, ticket_deadline.require_live())
                # Build a fresh Request. AsyncClient's cookie jar can receive
                # downstream cookies but is never consulted for subsequent sends.
                request = httpx.Request(route.method, url, headers=forwarded, content=content,
                    extensions={"timeout": httpx.Timeout(timeout, connect=min(3, timeout)).as_dict()})
                response = await self.client.send(request, stream=True)
                ticket_deadline.require_live()
                expected_status = 202 if route.action == "challenge" else 200
                if response.status_code != expected_status:
                    states = {400: "invalid_request", 401: "denied", 403: "denied", 503: "unavailable"}
                    status = response.status_code
                    outgoing = JSONResponse({"state": states.get(status, "unavailable")},
                        status if status in states else 503, headers=response_headers)
                else:
                    mime = ("text/event-stream" if route.action == "read/stream" else "application/json")
                    if (response.headers.get(BINDING_PRECONDITION.decode()) != self.config.binding
                            or response.headers.get("content-type", "").split(";", 1)[0].lower() != mime
                            or response.headers.get("content-encoding", "identity") != "identity"
                            or "set-cookie" in response.headers):
                        raise AssertionUnavailable()
                    if route.stream:
                        outgoing = StreamingResponse(self._frames(response, ticket_deadline), media_type=mime, headers=response_headers)
                    else:
                        body = bytearray()
                        limit = 256 if enrollment is not None else 16384 if route.lifecycle else _MAX_DATA_BYTES
                        async for chunk in response.aiter_raw():
                            ticket_deadline.require_live()
                            if len(body) + len(chunk) > limit:
                                raise AssertionUnavailable()
                            body.extend(chunk)
                        if binding_revision is not None and route.action in {"challenge", "issue", "status"}:
                            try:
                                result = json.loads(body, object_pairs_hook=_unique_object)
                                context = result if route.action == "challenge" else result["session_context"]
                                observed = context["binding_revision"]
                            except (KeyError, TypeError, ValueError, RecursionError):
                                raise AssertionUnavailable() from None
                            if type(observed) is not int or observed != binding_revision:
                                raise AssertionRefused()
                        if enrollment is not None:
                            outgoing = JSONResponse(_verified_enrollment_response(body, enrollment.response_sha256),
                                headers=response_headers)
                        else:
                            outgoing = Response(bytes(body), expected_status, media_type=mime, headers=response_headers)
                        del body
            ticket_deadline.require_live()
            if check_current is not None:
                await check_current()
            await outgoing(scope, receive, send_live)
        except (AssertionRefused, TimeoutError, asyncio.TimeoutError):
            if not started:
                if ticket_deadline.remaining() <= 0:
                    raise AssertionRefused() from None
                raise
            # After response start, close the stream or let ASGI abort an
            # incomplete finite response. Never send a second response start.
            if route.stream:
                with anyio.move_on_after(2):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            if response is not None:
                with anyio.move_on_after(2, shield=True):
                    await response.aclose()

    async def _serve(self, scope, receive, send, route, headers, ticket, enrollment):
        keys = await self.keys.get(ticket)
        admitted_at, wall_at_admission = monotonic(), time.time()
        proof = None
        if enrollment:
            attested = verify_entry_enrollment_ticket(ticket, keys, expected=self.config.ticket)
            expires_at = attested.expires_at
            proof = _EnrollmentExchange(hashlib.sha256(ticket.encode("ascii")).hexdigest(),
                attested.response_sha256)
        else:
            expires_at = verify_entry_ticket(ticket, keys, expected=self.config.ticket)
        deadline = _TicketDeadline(expires_at, admitted_at + (expires_at - wall_at_admission))
        await self._relay(scope, receive, send, route, headers, deadline, enrollment=proof)


@dataclass(frozen=True)
class AttachmentEntryConfig:
    ticket: "ExpectedAttachment"
    connector_socket: str

    def __post_init__(self):
        from .owner_connector_observation import CONNECTOR_SOCKET
        from .workspace_entry_assertion import ExpectedAttachment

        if type(self.ticket) is not ExpectedAttachment or self.connector_socket != str(CONNECTOR_SOCKET):
            raise ValueError("invalid workspace attachment entry")


class AttachmentReadEntry:
    """Serve enrollment receipts and scoped reads through one attached listener."""

    def __init__(self, config, root):
        from .attachment_target_read import AttachmentTargetRead

        self.config = config
        self.root = root
        self.authority = urlsplit(config.ticket.entry_origin).netloc
        self.keys = WorkspaceKeyset(config.ticket.issuer)
        ticket = config.ticket
        self.attachment = Attachment(ticket.issuer, ticket.subject, ticket.workspace_id,
                                     ticket.attachment_id, ticket.attachment_generation, ticket.entry_origin)
        self._target_reads = AttachmentTargetRead(
            self.attachment, ticket.operational_origin, config.connector_socket,
            require_current_carrier=self._require_current_carrier)
        self._membership = None

    def _attachment_record(self):
        from ..commands.owner_workspace_attachment import _json
        from ..commands.owner_stdio import StdioRefused
        from .owner_server import OwnerServerConfigurationError, _private_directory

        try:
            directory = self.root / "state/workspace-attachment"
            if directory.resolve() != directory:
                raise AccessDenied("workspace_attachment_denied")
            _private_directory(directory)
            record = _json(directory / "receipt.json")
            if record["binding"]["workspace"] != asdict(self.config.ticket):
                raise AccessDenied("workspace_attachment_denied")
            return record
        except (OwnerServerConfigurationError, StdioRefused, OSError, TypeError, ValueError, KeyError):
            raise AccessDenied("workspace_attachment_denied") from None

    async def _current_member(self, record):
        from .owner_connector_observation import observe_connector

        try:
            binding = record["binding"]
            expected = (binding["native_user_id"], binding["stable_node_id"])
        except (KeyError, TypeError):
            raise AccessDenied("workspace_attachment_denied") from None
        try:
            observed = await asyncio.wait_for(asyncio.to_thread(observe_connector, carrier=True), timeout=5)
        except OSError:
            raise AccessUnavailable("workspace_attachment_unavailable") from None
        if observed != expected:
            raise AccessDenied("workspace_attachment_denied")
        return observed

    async def _require_current_carrier(self):
        try:
            await self._current_member(self._attachment_record())
        except TimeoutError:
            raise AccessUnavailable("workspace_attachment_unavailable") from None

    async def _serve_membership(self, scope, receive, send):
        from .owner_connector_observation import _BINARY

        # The immutable receipt selects the node. The signed request is
        # checked before the receiver re-observes the persisted carrier.
        try:
            node = self._attachment_record()["binding"]["stable_node_id"]
            if self._membership is None:
                self._membership = WorkspaceMembership(
                    self.attachment, tailscale_binary=_BINARY, daemon_socket=self.config.connector_socket,
                    stable_node=node, require_current_carrier=self._require_current_carrier)
        except (AccessDenied, TypeError, KeyError, ValueError):
            await JSONResponse({"state": "denied"}, 403, headers={"Cache-Control": "private, no-store"})(scope, receive, send)
            return
        await self._membership(scope, receive, send)

    async def __call__(self, scope, receive, send):
        from .owner_ingress import _NAMESPACE
        from .owner_target_receipt import redeem_target_receipt, requested_target_receipt, verify_target_receipt
        from .workspace_entry_assertion import verify_attachment_ticket

        if scope["type"] in {"lifespan", "websocket"}:
            await self._target_reads(scope, receive, send)
            return
        if scope["type"] != "http":
            return
        if scope["path"].startswith(PREFIX):
            await self._target_reads(scope, receive, send)
            return
        if scope["path"] == MEMBERSHIP_PATH:
            await self._serve_membership(scope, receive, send)
            return
        headers = {"Cache-Control": "private, no-store"}
        try:
            if (scope["path"] != ENROLLMENT_PATH or _header(scope, b"host") != self.authority
                    or _header(scope, b"origin") != self.config.ticket.issuer
                    or _header(scope, b"cookie") is not None):
                raise AccessDenied("workspace_attachment_denied")
            _enrollment_route(scope)
            ticket = _header(scope, TICKET_HEADER)
            if not ticket or not 1 <= len(ticket) <= 8192:
                raise AccessDenied("workspace_attachment_denied")
            await asyncio.wait_for(_require_empty_body(receive), timeout=2)
            keys = await self.keys.get(ticket)
            target = requested_target_receipt(ticket)
            proof = None if target else verify_attachment_ticket(ticket, keys, expected=self.config.ticket)
            record = self._attachment_record()
            binding = record["binding"]
            member = (binding["native_user_id"], binding["stable_node_id"])
            if not target and (record["expires_at"] != proof.expires_at
                    or not hmac.compare_digest(record["ticket_sha256"], hashlib.sha256(ticket.encode("ascii")).hexdigest())):
                raise AccessDenied("workspace_attachment_denied")
            claims = verify_target_receipt(ticket, keys, self.config.ticket, member) if target else None
            await self._current_member(record)
            if target:
                data = await asyncio.wait_for(redeem_target_receipt(self.config, ticket, claims), timeout=8)
                expires_at = claims["exp"]
            else:
                data = _verified_enrollment_response(json.dumps({"response": record["response"]}), proof.response_sha256)
                native = json.dumps([_NAMESPACE, *member], separators=(",", ":"))
                data["native_peer_sha256"] = hashlib.sha256(native.encode("ascii")).hexdigest()
                expires_at = proof.expires_at
            if time.time() >= expires_at:
                raise AccessDenied("workspace_attachment_denied")
        except (AccessDenied, AssertionRefused, InvalidRequest, OSError, TypeError, ValueError, KeyError):
            await JSONResponse({"state": "denied"}, 403, headers=headers)(scope, receive, send)
            return
        except (AccessUnavailable, AssertionUnavailable, httpx.HTTPError, asyncio.TimeoutError):
            await JSONResponse({"state": "unavailable"}, 503, headers=headers)(scope, receive, send)
            return
        await JSONResponse(data, 200, headers=headers)(scope, receive, send)
