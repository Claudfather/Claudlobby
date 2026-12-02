"""Opt-in direct connected reads; no cookie, action route or private-data proxy."""
import asyncio
import math
import time
from urllib.parse import parse_qsl

from starlette.responses import JSONResponse

from .owner_access import AccessDenied, AccessUnavailable, PrincipalRef, VerifiedReader
from .owner_connector import BINDING_PRECONDITION, WorkspaceMemberPeer, is_connector_peer
from .owner_source import SourceUnavailable
from .owner_observation import owner_read_profile
from .owner_workspace_http import WorkspaceBootstrapHTTP, InvalidRequest, _header, _json, _DEADLINE
from .owner_view import _ReadStopped
from .owner_workspace import WorkspaceBinding
from .session_assertion import verify_session_assertion
from .workspace_assertion import _HOST, _canonical_32_bytes, _canonical_uuid
from .workspace_entry_assertion import SHA256


PREFIX = "/api/owner/connected/"
ENROLLMENT_ACTION = "enrollment"
READ_SECONDS = 15
_METHODS = {"challenge": "POST", "issue": "POST", "status": "GET", "renew": "POST", "logout": "POST",
            ENROLLMENT_ACTION: "POST"}
_READS = {
    "summary": (), "overview": (), "fleets": (), "channel": ("fleet", "limit"),
    "tasks": ("fleet", "cursor"), "identities": ("fleet",), "inventory": ("fleet",),
    "org": ("fleet",), "utilization": ("fleet",), "equipment": ("alias",),
    "search": ("q", "fleet", "limit"), "grid": ("fleet", "focus"),
    "presence": ("fleet",), "trust": (), "stream": ("cursor", "once"),
}


def _token(scope):
    value = _header(scope, b"authorization")
    if not value or not value.startswith("Bearer ") or not _canonical_32_bytes(value[7:]):
        raise AccessDenied("connected_session_denied")
    return value[7:]


def _validate_issue_payload(payload, *, connector):
    fields = {"nonce", "assertion"}
    if connector and "replace_token" in payload:
        fields.add("replace_token")
    if (set(payload) != fields or not _canonical_32_bytes(payload["nonce"])
            or "replace_token" in fields and not _canonical_32_bytes(payload["replace_token"])
            or not isinstance(payload["assertion"], str) or not payload["assertion"].isascii()
            or not 1 <= len(payload["assertion"]) <= 8192):
        raise InvalidRequest


class ConnectedReadHTTP(WorkspaceBootstrapHTTP):
    """Reuse bounded bootstrap work/key owners; delegate one canonical read app."""
    methods = frozenset({"GET", "POST", "OPTIONS"})

    def response_seconds(self, scope):
        return 35 if scope["method"] == "POST" and scope["path"] == PREFIX + "issue" else 15
    def __init__(self, access, *, config, authority, verify_principal, read_app, verify_connected_peer=None):
        super().__init__(access, config=config, authority=authority, verify_principal=verify_principal)
        self.verify_connected_peer = verify_connected_peer
        self.connected = access.connected()
        self.read_app = read_app.with_admission(self._reader, self._admit_reader)
        self._readers = set()
        self.finite_reads = read_app.state.finite_reads

    async def shutdown(self):
        # The corrected bootstrap owns cancellation/drain of mutation workers.
        await super().shutdown()
        await self.finite_reads.shutdown()
        readers = tuple(self._readers)
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)

    def _boundary(self, scope):
        if (_header(scope, b"host") != self.authority
                or _header(scope, b"origin") != self.config.operational_origin
                or _header(scope, b"cookie") is not None):
            raise AccessDenied("connected_session_denied")

    def _binding_config(self, scope, binding, principal):
        if (binding.issuer != self.config.issuer
                or binding.operational_origin != self.config.operational_origin):
            raise AccessDenied("connected_session_denied")
        expected = _header(scope, BINDING_PRECONDITION)
        if expected is not None:
            if not is_connector_peer(principal):
                raise AccessDenied("connected_session_denied")
            if isinstance(binding, WorkspaceBinding):
                host_uid, generation = binding.owner.host_uid, binding.generation
            else:
                host_uid, generation = binding.host_uid, binding.binding_generation
            if expected != f"{host_uid}:{generation}:{binding.subject}:{binding.workspace_id}":
                raise AccessDenied("connected_session_denied")

    async def _reader(self, scope):
        token = _token(scope)
        principal = await self._read_principal(scope)
        return VerifiedReader(principal, token)

    async def _principal(self, scope, deadline):
        if self.verify_connected_peer is None:
            return await super()._principal(scope, deadline)
        principal = await asyncio.wait_for(self.verify_connected_peer(scope),
                                          max(0, deadline - time.monotonic()))
        if type(principal) is not PrincipalRef and not is_connector_peer(principal):
            raise AccessDenied("connected_session_denied")
        return principal

    async def _read_principal(self, scope):
        try:
            return await self._principal(scope, time.monotonic() + READ_SECONDS)
        except (AccessDenied, AccessUnavailable):
            raise
        except Exception:
            raise AccessUnavailable() from None

    async def _admit_reader(self, scope, reader, host_uid):
        token = _DEADLINE.set(time.monotonic() + READ_SECONDS)
        try:
            principal = await self._read_principal(scope)
            if principal != reader.principal:
                raise AccessDenied("connected_session_denied")
            admission = await self._blocking(self.connected.authorize_reader, reader.token, principal,
                host_uid=host_uid, operational_origin=self.config.operational_origin)
            self._binding_config(scope, admission.binding, principal)
        except asyncio.TimeoutError:
            raise AccessUnavailable() from None
        finally:
            _DEADLINE.reset(token)

    def _session_source(self,principal):
        if is_connector_peer(principal):
            return self._source()
        from .owner_setup import OwnerSetup
        try: return self._setup_source()
        except SourceUnavailable:
            # A partially applied canonical activation may leave an unbound
            # recorder. Only the locally granted original activation is recoverable;
            # read/action routes continue to require their recorder admission.
            try:
                return OwnerSetup(self.access).recovery_host(principal)
            except (AccessDenied, AccessUnavailable):
                pass
            raise  # Preserve the original recorder classification.

    @staticmethod
    def _connector_source(principal, host_uid, expected_host_uid):
        if is_connector_peer(principal) and host_uid != expected_host_uid:
            raise AccessDenied("connected_session_denied")

    async def _check_closing_source(self, principal, expected_host_uid):
        host_uid = await self._blocking(self._session_source, principal)
        self._connector_source(principal, host_uid, expected_host_uid)

    async def _admission(self, scope, token, principal):
        # A fresh source preflight precedes any session mutation.
        host_uid = await self._blocking(self._session_source,principal)
        admission = await self._blocking(self.connected.authorize_reader, token, principal,
            host_uid=host_uid, operational_origin=self.config.operational_origin)
        self._binding_config(scope, admission.binding, principal)
        return admission

    def _ready(self, admission, principal):
        binding = admission.binding
        now = self.access._now()
        if not admission.created_at <= now < admission.expires_at:
            raise AccessDenied("connected_session_denied")
        try:
            host_uid = self._source()
            self._connector_source(principal, host_uid, admission.owner.host_uid)
            setup_only=False
        except SourceUnavailable:
            if is_connector_peer(principal):
                raise
            # Setup-only is a positive admission, never a generic outage label.
            if self._session_source(admission.owner.principal) != admission.owner.host_uid:
                raise AccessDenied("connected_session_denied")
            setup_only=True
        return {"version": 1, "state": "setup_only" if setup_only else "ready",
            **({"session_mode": "website-read-only"} if is_connector_peer(principal) else {}),
            "expires_in": max(0, math.floor(admission.expires_at - now)),
            ("setup_profile" if setup_only else "read_profile"): (
                {"version": 2, "profile": "first-team-setup-v2", "host_uid": admission.owner.host_uid}
                if setup_only else owner_read_profile(admission.owner.host_uid)),
            "session_context": {"issuer": binding.issuer, "subject": binding.subject,
                "workspace_id": binding.workspace_id, "binding_revision": binding.revision,
                "binding_generation": binding.generation, "operational_origin": binding.operational_origin}}

    async def _perform(self, scope, receive):
        deadline = _DEADLINE.get()
        action = scope["path"][len(PREFIX):]
        if scope["method"] == "OPTIONS":
            method, allowed = self._preflight_fields(scope, action)
            await self._preflight(scope, method, allowed)
            return None, 204
        if action == ENROLLMENT_ACTION:
            if (_header(scope, BINDING_PRECONDITION) is None
                    or _header(scope, b"x-claudlobby-workspace-access") is not None
                    or _header(scope, b"authorization") is not None
                    or _header(scope, b"x-claudlobby-owner") != "1"
                    or _header(scope, b"content-type") != "application/json"):
                raise AccessDenied("connected_session_denied")
            principal = await self._principal(scope, deadline)
            if not is_connector_peer(principal):
                raise AccessDenied("connected_session_denied")
            binding = await self._blocking(self.connected.active_binding, principal)
            self._binding_config(scope, binding, principal)
            payload = await asyncio.wait_for(_json(receive, 256), 5)
            digest = payload.get("ticket_sha256")
            if set(payload) != {"ticket_sha256"} or not isinstance(digest, str) or not SHA256.fullmatch(digest):
                raise InvalidRequest
            # Re-verify the ingress peer and source after receiving the body.
            if await self._principal(scope, deadline) != principal:
                raise AccessDenied("connected_session_denied")
            await self._check_closing_source(principal, binding.owner.host_uid)
            response = await self._blocking(self.connected.connector.enrollment_response, digest, principal,
                expected_binding=binding, host_uid=binding.owner.host_uid,
                operational_origin=self.config.operational_origin)
            result = {"response": response}
            if type(principal) is WorkspaceMemberPeer:
                result.update(host_uid=binding.owner.host_uid, binding_generation=binding.generation,
                              binding_revision=binding.revision)
            return result, 200
        if action in {"challenge", "issue"}:
            if _header(scope, b"authorization") is not None:
                raise AccessDenied("connected_session_denied")
        else:
            token = _token(scope)
        principal = await self._principal(scope, deadline)
        host_uid = await self._blocking(self._session_source,principal)
        if action != "status":
            if (_header(scope, b"x-claudlobby-owner") != "1"
                    or (_header(scope, b"content-type") or "").split(";", 1)[0].lower() != "application/json"):
                raise AccessDenied("connected_session_denied")
            payload = await asyncio.wait_for(_json(receive, 16384 if action == "issue" else 1024), 5)
            if action == "issue":
                _validate_issue_payload(payload, connector=is_connector_peer(principal))
            elif payload:
                raise InvalidRequest
        if action == "challenge":
            # Refuse mismatched configuration before inserting a challenge.
            with_binding = await self._blocking(self.connected.active_binding, principal)
            self._binding_config(scope, with_binding, principal)
            self._connector_source(principal, host_uid, with_binding.owner.host_uid)
            begin_args = ({"expected_binding": with_binding} if _header(scope, BINDING_PRECONDITION) is not None else {})
            challenge = await self._blocking(self.connected.begin, principal, **begin_args)
            e = challenge.expected
            self._binding_config(scope, e, principal)
            body = {"version": 1, "state": "awaiting_session_assertion", "nonce": e.nonce,
                "issuer": e.issuer, "host_uid": e.host_uid, "operational_origin": e.operational_origin,
                "binding_revision": e.binding_revision, "binding_generation": e.binding_generation,
                "expires_at": math.floor(challenge.expires_at)}
            principal = await self._principal(scope, deadline)
            await self._check_closing_source(principal, e.host_uid)
            await self._blocking(self.connected.admit_challenge, challenge, principal)
            return body, 202
        if action == "issue":
            expected = await self._blocking(self.connected.expected, payload["nonce"], principal)
            self._binding_config(scope, expected, principal)
            self._connector_source(principal, host_uid, expected.host_uid)
            keys = await self.keys.get(payload["assertion"])
            attestation = await self._blocking(verify_session_assertion, payload["assertion"], keys, expected=expected)
            principal = await self._principal(scope, deadline)
            await self._check_closing_source(principal, expected.host_uid)
            session = await self._blocking(self.connected.issue, attestation, principal,
                                           replace_token=payload.get("replace_token"))
            token = session.token
        else:
            admission = await self._admission(scope, token, principal)
            if action == "logout":
                await self._blocking(self.connected.end, token, principal, host_uid=host_uid,
                                     operational_origin=self.config.operational_origin)
                # Final current owner/binding check, without requiring the deleted token.
                principal = await self._principal(scope, deadline)
                closing_host_uid = await self._blocking(self._session_source,principal)
                binding = await self._blocking(self.connected.active_binding, principal)
                self._connector_source(principal, closing_host_uid, binding.owner.host_uid)
                self._binding_config(scope, binding, principal)
                if binding != admission.binding:
                    raise AccessDenied("connected_session_denied")
                return {"version": 1, "state": "signed_out"}, 200
            if action == "renew":
                session = await self._blocking(self.connected.renew, token, principal, host_uid=host_uid,
                                              operational_origin=self.config.operational_origin)
                token = session.token
        principal = await self._principal(scope, deadline)
        admission = await self._admission(scope, token, principal)
        body = await self._blocking(self._ready, admission, principal)
        if action in {"issue", "renew"}:
            body["token"] = token
        return body, 200

    async def _preflight(self, scope, method, headers):
        requested = _header(scope, b"access-control-request-headers") or ""
        fields = [x.strip().lower() for x in requested.split(",") if x.strip()]
        if (_header(scope, b"authorization") is not None
                or _header(scope, b"access-control-request-method") != method
                or len(fields) != len(set(fields)) or set(fields) != set(headers)):
            raise AccessDenied("connected_session_denied")
        token = _DEADLINE.set(time.monotonic() + READ_SECONDS)
        try:
            principal = await self._read_principal(scope)
            if scope["path"].startswith(PREFIX+"read/"):
                host_uid = await self._blocking(self._source)
            else:
                host_uid = await self._blocking(self._session_source,principal)
            binding = await self._blocking(self.connected.active_binding, principal)
            self._binding_config(scope, binding, principal)
            self._connector_source(principal, host_uid, binding.owner.host_uid)
        except asyncio.TimeoutError:
            raise AccessUnavailable() from None
        finally:
            _DEADLINE.reset(token)

    @staticmethod
    def _preflight_fields(scope, action):
        is_read = action.startswith("read/")
        suffix = action[5:] if is_read else None
        method = "GET" if is_read else _METHODS[action]
        allowed = (["authorization"] if is_read or action == "status" else
            ["content-type", "x-claudlobby-owner"] + ([] if action in {"challenge", "issue"} else ["authorization"]))
        if suffix == "stream" and "last-event-id" in (_header(scope, b"access-control-request-headers") or "").lower():
            allowed += ["last-event-id"]
        if is_read and _header(scope, b"access-control-request-method") == "HEAD":
            method = "HEAD"
        return method, allowed

    @staticmethod
    def _read_route(scope, suffix):
        if suffix.startswith("tasks/"):
            from .ids import ID_PATTERNS
            import re
            if not re.fullmatch(ID_PATTERNS["work_item"], suffix[6:]):
                raise InvalidRequest
            fields = ("fleet",)
        elif suffix in _READS:
            fields = _READS[suffix]
        else:
            raise InvalidRequest
        try:
            raw = scope.get("query_string", b"").decode("ascii")
            query = parse_qsl(raw, keep_blank_values=True, strict_parsing=True) if raw else []
        except (ValueError, UnicodeError):
            raise InvalidRequest from None
        if len(query) != len({k for k, _ in query}) or any(k not in fields for k, _ in query):
            raise InvalidRequest

    async def __call__(self, scope, receive, send):
        if scope["method"] == "HEAD":
            downstream = send
            async def send(message):
                if message["type"] == "http.response.body":
                    message = {**message, "body": b""}
                await downstream(message)
        headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                   "Vary": "Origin", "X-Content-Type-Options": "nosniff"}
        try:
            self._boundary(scope)
            expected_binding = _header(scope, BINDING_PRECONDITION)
            if expected_binding is not None:
                parts = expected_binding.split(":")
                if (len(parts) != 4 or not _HOST.fullmatch(parts[0])
                        or not all(_canonical_uuid(value) for value in parts[1:])):
                    raise AccessDenied("connected_session_denied")
        except AccessDenied:
            await JSONResponse({"state": "denied"}, 403, headers=headers)(scope, receive, send)
            return
        headers["Access-Control-Allow-Origin"] = self.config.operational_origin
        if expected_binding is not None:
            headers[BINDING_PRECONDITION.decode()] = expected_binding
        action = scope["path"][len(PREFIX):]
        is_read = action.startswith("read/")
        suffix = action[5:] if is_read else None
        method = "GET" if is_read else _METHODS.get(action)
        try:
            if (method is None or (not is_read and scope.get("query_string"))
                    or action == ENROLLMENT_ACTION and scope.get("raw_path", scope["path"].encode()) != scope["path"].encode()):
                raise InvalidRequest
            if action == ENROLLMENT_ACTION and scope["method"] != "POST":
                raise AccessDenied("connected_session_denied")
            if is_read:
                self._read_route(scope, suffix)
            if self._stopping:
                await JSONResponse({"state": "unavailable"}, 503, headers=headers)(scope, receive, send)
                return
            started = asyncio.Event()
            head = is_read and scope["method"] == "HEAD"
            async def cors_send(message):
                if message["type"] == "http.response.start":
                    names = {key.lower().encode() for key in headers}
                    message = {**message, "headers": [(k, v) for k, v in message.get("headers", [])
                        if k.lower() not in names] + [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
                    started.set()
                if head and suffix == "stream" and message["type"] == "http.response.body" and message.get("more_body"):
                    # The canonical gate has already admitted this first chunk.
                    # Finish HEAD now and unwind its producer through that gate,
                    # preserving original GET query validation without an idle tail.
                    await send({**message, "body": b"", "more_body": False})
                    raise _ReadStopped()
                await send(message)
            if scope["method"] == "OPTIONS":
                method, allowed = self._preflight_fields(scope, action)
                headers.update({"Access-Control-Allow-Methods": method,
                    "Access-Control-Allow-Headers": ", ".join(allowed),
                    "Vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"})
                # Read query shape was already checked; no query enters OPTIONS
                # authority. Reuse the same owned deadline/cancel/drain machinery.
                await super().__call__({**scope, "query_string": b""}, receive, cors_send)
            elif scope["method"] != method and not (is_read and scope["method"] == "HEAD"):
                await JSONResponse({"state": "denied"}, 405,
                    headers={**headers, "Allow": "GET, HEAD, OPTIONS" if is_read else method + ", OPTIONS"})(scope, receive, send)
            elif is_read:
                # Canonical API routes are GET-only. HEAD traverses their exact
                # query/source/response gates, with only the outgoing body removed.
                inner = {**scope, "method": "GET", "path": "/api/" + suffix,
                         "raw_path": ("/api/" + suffix).encode()}
                if suffix != "stream":
                    await self.finite_reads.run(self.read_app, inner, receive, cors_send)
                    return
                job = asyncio.create_task(self.read_app(inner, receive, cors_send))
                self._readers.add(job)
                try:
                    ready = asyncio.create_task(started.wait())
                    try:
                        done, _ = await asyncio.wait({job, ready}, timeout=READ_SECONDS,
                                                     return_when=asyncio.FIRST_COMPLETED)
                        if not done:
                            raise asyncio.TimeoutError
                    finally:
                        ready.cancel()
                        await asyncio.gather(ready, return_exceptions=True)
                    # Only stream establishment has a deadline. A healthy stream
                    # has no idle deadline; cancellation still unwinds its producer.
                    await asyncio.wait({job})
                    if job.cancelled():
                        if not self._stopping:
                            raise asyncio.CancelledError
                        if not started.is_set():
                            await JSONResponse({"state": "unavailable"}, 503, headers=headers)(scope, receive, send)
                    else:
                        job.result()
                except asyncio.TimeoutError:
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
                    if not started.is_set():
                        await JSONResponse({"state": "unavailable"}, 503, headers=headers)(scope, receive, send)
                    # Never replace a stream response after headers have started.
                finally:
                    if not job.done():
                        job.cancel()
                        await asyncio.gather(job, return_exceptions=True)
                    self._readers.discard(job)
            else:
                # Delegate the corrected bootstrap deadline/drain machinery.
                await super().__call__(scope, receive, cors_send if expected_binding is not None else send)
        except AccessDenied:
            await JSONResponse({"state": "denied"}, 403, headers=headers)(scope, receive, send)
        except InvalidRequest:
            await JSONResponse({"state": "invalid_request"}, 400, headers=headers)(scope, receive, send)
        except AccessUnavailable:
            await JSONResponse({"state": "unavailable"}, 503, headers=headers)(scope, receive, send)
