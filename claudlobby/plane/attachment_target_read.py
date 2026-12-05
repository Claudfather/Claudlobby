"""Route an attached workspace's bounded read traffic to a verified private target."""

import time
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

import anyio

from .owner_access import AccessDenied, AccessUnavailable
from .owner_read_entry import WorkspaceReadAdmission, WorkspaceReadEntry, WorkspaceReadEntryConfig, _TicketDeadline
from .owner_workspace_jwks import WorkspaceKeyset
from .workspace_assertion import AssertionRefused, AssertionUnavailable, _canonical_uuid, _origin
from .workspace_entry_assertion import ExpectedEntryTicket, verify_workspace_ticket
from .workspace_membership import AttachmentIntrospection

PURPOSE = "claudfather-workspace-target-read-v1"
_CLAIMS = frozenset({
    "iat", "nbf", "exp", "jti", "context_generation", "registration_id",
    "reference_id", "revision", "private_origin", "host_uid", "binding_generation", "binding_revision",
})
_RECHECK_SECONDS = 2


class TargetIntrospection(AttachmentIntrospection):
    path = "/api/plane/workspace-entry-ticket"


class AttachmentTargetRead(WorkspaceReadAdmission):
    """Serve existing connected read routes on a verified attachment's listener."""

    def __init__(self, attachment, operational_origin, connector_socket, *, require_current_carrier):
        if (not _origin(operational_origin, False)
                or operational_origin in (attachment.service_origin, attachment.issuer)
                or not isinstance(connector_socket, str) or not Path(connector_socket).is_absolute()
                or "\x00" in connector_socket):
            raise ValueError("invalid attached workspace read configuration")
        self.issuer = attachment.issuer
        self.operational_origin = operational_origin
        self.authority = urlsplit(attachment.service_origin).netloc
        self._connector_socket = connector_socket
        self._require_current_carrier = require_current_carrier
        self._fixed_claims = {
            "iss": attachment.issuer,
            "sub": attachment.subject,
            "workspace_id": attachment.workspace_id,
            "attachment_id": attachment.attachment_id,
            "generation": attachment.generation,
            "operational_origin": operational_origin,
            "purpose": PURPOSE,
            "aud": attachment.service_origin + "/api/workspace-entry",
        }
        self._entry_origin = attachment.service_origin
        self.keys = WorkspaceKeyset(self.issuer)
        self._introspect = TargetIntrospection(self.issuer)
        self._active = {False: 0, True: 0}

    async def _lifespan(self, receive, send):
        if (await receive())["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
            if (await receive())["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})

    async def _prove(self, ticket):
        keys = await self.keys.get(ticket)
        admitted_at, wall_at_admission = monotonic(), time.time()
        claims = verify_workspace_ticket(ticket, keys, fixed_claims=self._fixed_claims,
                                        claims_set=self._fixed_claims.keys() | _CLAIMS, lifetime=30,
                                        allow_session_id=True)
        private_origin = claims["private_origin"]
        binding_revision = claims["binding_revision"]
        if (type(binding_revision) is not int or not 0 < binding_revision < 2**53
                or not all(_canonical_uuid(claims[key]) for key in ("context_generation", "registration_id"))
                or not _origin(private_origin, False) or urlsplit(private_origin).port is not None):
            raise AssertionRefused()
        try:
            expected = ExpectedEntryTicket(self.issuer, claims["sub"], claims["workspace_id"],
                claims["reference_id"], claims["revision"], self.operational_origin, self._entry_origin)
            config = WorkspaceReadEntryConfig(expected, private_origin, claims["host_uid"],
                                              claims["binding_generation"], self._connector_socket)
        except ValueError:
            raise AssertionRefused() from None
        expires_at = claims["exp"]
        return config, binding_revision, _TicketDeadline(expires_at, admitted_at + expires_at - wall_at_admission)

    async def _serve(self, scope, receive, send, route, headers, ticket, enrollment):
        config, binding_revision, deadline = await self._prove(ticket)

        async def check_current():
            try:
                with anyio.fail_after(deadline.require_live()):
                    await self._introspect(ticket)
            except AccessDenied:
                raise AssertionRefused() from None
            except AccessUnavailable:
                raise AssertionUnavailable() from None
            deadline.require_live()

        await check_current()
        try:
            with anyio.fail_after(deadline.require_live()):
                await self._require_current_carrier()
        except AccessUnavailable:
            raise AssertionUnavailable() from None
        relay = WorkspaceReadEntry(config)
        async with relay.client:
            if not route.stream:
                await relay._relay(scope, receive, send, route, headers, deadline, check_current=check_current,
                                   binding_revision=binding_revision)
                return
            await self._stream(relay, scope, receive, send, route, headers, deadline, check_current)

    async def _stream(self, relay, scope, receive, send, route, headers, deadline, check_current):
        response_started = anyio.Event()
        closed = False
        withdrawn = None
        relay_error = None

        async def track(message):
            nonlocal closed
            await send(message)
            if message["type"] == "http.response.start":
                response_started.set()
            elif not message.get("more_body"):
                closed = True

        async def monitor():
            nonlocal withdrawn
            await response_started.wait()
            while True:
                await anyio.sleep(_RECHECK_SECONDS)
                try:
                    await check_current()
                except (AssertionRefused, AssertionUnavailable, TimeoutError) as exc:
                    withdrawn = exc
                    group.cancel_scope.cancel()
                    return

        async with anyio.create_task_group() as group:
            group.start_soon(monitor)
            try:
                await relay._relay(scope, receive, track, route, headers, deadline, check_current=check_current)
            except Exception as exc:
                relay_error = exc
            finally:
                group.cancel_scope.cancel()
        failure = withdrawn or relay_error
        if failure is not None:
            if not response_started.is_set():
                raise failure
            if not closed:
                with anyio.move_on_after(2):
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
