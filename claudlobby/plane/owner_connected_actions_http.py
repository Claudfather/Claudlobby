"""Finite connected action carrier; effects stay with the canonical owner engines."""
import asyncio
import re
import sys
import time

from starlette.responses import JSONResponse, Response

from ..phase_timing import collecting, describe, phase
from ..operation_context import OperationContextError, OperationContextUnavailableError
from .owner_access import AccessDenied, AccessPending, AccessUnavailable, SaidRefusal, VerifiedReader
from .owner_action_authorization import ConnectedActionAuthorization
from .owner_actions import ActionNotStarted, OwnerActions
from .owner_connected_http import _token
from .owner_workspace_http import WorkspaceBootstrapHTTP, InvalidRequest, _header, _json, _DEADLINE

PREFIX = "/api/owner/connected/actions/"
# The owner service (the HTTPS ingress and the SSH carrier) carries reads, messages, nudges, feedback and
# answers to a bot's question. A permission is answered in a run that the person confirms
# (commands/host_owner_setup.py), and instructions are edited on the command line.
_NOT_CARRIED = frozenset({"mission-read", "mission-preview", "mission-recompose", "mission-status"})
_OPERATIONS = frozenset({"context", "prepare", "send", "receipt"}) | _NOT_CARRIED
_KINDS = ("message", "nudge", "feedback", "answer")
#: Open to a session for a connection over the website's page, for the kinds in ``LENT_ACTIONS``.
_LENT_OPERATIONS = frozenset({"context", "send", "receipt"})


_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _said(exc):
    return {"code": exc.code} if isinstance(exc, SaidRefusal) else {}


def _log_refusal(operation, status, exc):
    """One stderr line for a refused or failed action: the fixed operation name, the status, the
    exception class and any refusal code. Never a body, a message text, an identifier or a secret."""
    refusal = getattr(exc, "refusal", None)
    names = type(exc).__name__ + ("/" + type(refusal).__name__ if refusal is not None else "")
    code = getattr(refusal if refusal is not None else exc, "code", None)
    detail = f", code {code}" if isinstance(code, str) and _CODE.fullmatch(code) else ""
    print(f"owner-actions: {operation} answered {status} ({names}{detail})", file=sys.stderr, flush=True)


class ConnectedActionsHTTP(WorkspaceBootstrapHTTP):
    """Separate eight-job queue; started synchronous work is always drained."""
    def __init__(self, access, *, config, authority, verify_principal, package=None):
        super().__init__(access, config=config, authority=authority, verify_principal=verify_principal)
        authorization = ConnectedActionAuthorization(access, config.issuer, config.operational_origin)
        self.actions = OwnerActions(access.root, package=package, authorization=authorization)

    def response_seconds(self, scope):
        return 45 if scope["path"].endswith("/send") else 15

    def _boundary(self, scope):
        if (_header(scope, b"host") != self.authority
                or _header(scope, b"origin") != self.config.operational_origin
                or _header(scope, b"cookie") is not None or scope.get("query_string")):
            raise AccessDenied("connected_session_denied")

    async def _admit(self, scope, operation):
        token = _token(scope)  # Reject malformed/missing bearer before native lookup.
        principal = await self._principal(scope, _DEADLINE.get())
        host = await self._blocking(self._source)
        await self._blocking(self.actions.authorization.authorize_read, token, principal, host_uid=host,
                             lent=operation in _LENT_OPERATIONS)
        return VerifiedReader(principal, token)

    async def _perform_action(self, scope, receive, operation, progress):
        if scope["method"] == "OPTIONS":
            if _header(scope, b"authorization") is not None:
                raise AccessDenied("connected_session_denied")
            requested = (_header(scope, b"access-control-request-headers") or "").lower().split(",")
            requested = [field.strip() for field in requested]
            if (_header(scope, b"access-control-request-method") != "POST"
                    or len(requested) != 3 or set(requested) != {"authorization", "content-type", "x-claudlobby-owner"}):
                raise AccessDenied("connected_session_denied")
            principal = await self._principal(scope, _DEADLINE.get())
            await self._blocking(self._source)
            binding = await self._blocking(self.workspace.active_binding, principal)
            if binding.issuer != self.config.issuer or binding.operational_origin != self.config.operational_origin:
                raise AccessDenied("connected_session_denied")
            return None, 204
        if (_header(scope, b"x-claudlobby-owner") != "1"
                or (_header(scope, b"content-type") or "").split(";", 1)[0].lower() != "application/json"):
            raise AccessDenied("connected_session_denied")
        with phase("admit"):
            reader = await self._admit(scope, operation)
        payload = await asyncio.wait_for(_json(receive, 32768), 5)
        if type(payload) is dict and payload.get("kind", "message") not in _KINDS:
            raise AccessDenied("connected_permission_not_carried")
        # Conservative entry fence. Even queued/failed engine calls are unknown
        # unless the engine proves its own ActionNotStarted pre-adapter refusal.
        progress[0] = True
        result = await self._blocking(self.actions.dispatch, operation, reader, payload)
        # This closing check is part of the owned job and original deadline.
        # A changed native principal, workspace, source or grant hides the result.
        with phase("closing admit"):
            current = await self._admit(scope, operation)
            if current.principal != reader.principal:
                raise AccessDenied("connected_session_denied")
            await self._blocking(self.actions.admit_response, operation, current, result)
        return result, 200

    async def _response(self, scope, receive, operation, progress):
        with collecting() as phases:
            started = time.monotonic()
            body, status = await self._answer(scope, receive, operation, progress)
            if operation in {"send", "receipt"} and scope["method"] == "POST":
                # Where a send's seconds go: step names and milliseconds only.
                print(f"owner-actions: {operation} answered {status} in "
                      f"{round((time.monotonic() - started) * 1000)} ms ({describe(phases)})",
                      file=sys.stderr, flush=True)
        return body, status

    async def _answer(self, scope, receive, operation, progress):
        try:
            body, status = await self._perform_action(scope, receive, operation, progress)
        except ActionNotStarted as exc:
            status = 503 if isinstance(exc.refusal, (AccessUnavailable, OperationContextUnavailableError)) else 403
            body = {"state": "unavailable" if status == 503 else "denied", "effect": "not_started", **_said(exc.refusal)}
            _log_refusal(operation, status, exc)
        except AccessPending:
            # Only a message context may say "not yet"; any other operation refuses as before.
            status, body = (409, {"state": "pending", "code": "messages_pending"}) if operation == "context" \
                else (403, {"state": "denied"})
        except (AccessDenied, OperationContextError, InvalidRequest) as exc:
            status = 503 if isinstance(exc, OperationContextUnavailableError) else 403
            body = {"state": "unavailable" if status == 503 else "denied", **_said(exc)}
            _log_refusal(operation, status, exc)
        except (Exception, asyncio.CancelledError) as exc:
            # Cancellation is owned by this job's timer/shutdown. _blocking has
            # drained any started thread first; no claim that its effect stopped.
            # The browser hears only "unavailable"; the computer's log keeps the cause's class.
            body, status = {"state": "unavailable"}, 503
            _log_refusal(operation, status, exc)
        if operation == "send" and scope["method"] == "POST" and status in (403, 503) and not progress[0]:
            body["effect"] = "not_started"
        return body, status

    async def __call__(self, scope, receive, send):
        headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                   "Vary": "Origin", "X-Content-Type-Options": "nosniff"}
        operation = scope["path"][len(PREFIX):]
        try:
            self._boundary(scope)
        except AccessDenied:
            await JSONResponse({"state": "denied"}, 403, headers=headers)(scope, receive, send)
            return
        headers["Access-Control-Allow-Origin"] = self.config.operational_origin
        if operation not in _OPERATIONS:
            await JSONResponse({"state": "denied"}, 404, headers=headers)(scope, receive, send)
            return
        if operation in _NOT_CARRIED:
            await JSONResponse({"state": "denied"}, 403, headers=headers)(scope, receive, send)
            return
        if scope["method"] not in {"POST", "OPTIONS"}:
            await JSONResponse({"state": "denied"}, 405, headers={**headers, "Allow": "POST, OPTIONS"})(scope, receive, send)
            return
        if self._stopping or len(self._workers) >= 8:
            body = {"state": "unavailable"}
            print(f"owner-actions: {operation} answered 503 ({'stopping' if self._stopping else 'eight jobs busy'})",
                  file=sys.stderr, flush=True)
            if operation == "send" and scope["method"] == "POST":
                body["effect"] = "not_started"
            await JSONResponse(body, 503, headers=headers)(scope, receive, send)
            return
        progress = [False]
        seconds = self.response_seconds(scope)
        deadline = time.monotonic() + seconds
        token = _DEADLINE.set(deadline)
        try:
            job = asyncio.create_task(self._response(scope, receive, operation, progress))
        finally:
            _DEADLINE.reset(token)
        self._workers.add(job)
        self._operations[job] = False
        timer = asyncio.get_running_loop().call_later(seconds, self._cancel_operation, job)
        def finished(done):
            timer.cancel()
            self._workers.discard(done)
            self._operations.pop(done, None)
            if not done.cancelled():
                done.exception()
        job.add_done_callback(finished)
        # A disconnected caller drops only response ownership. The job stays
        # counted until its deadline/cancellation drains started local work.
        # Only this caller sends: operation cancellation cannot truncate a body.
        completed, _ = await asyncio.wait({job}, timeout=seconds)
        if completed:
            body, status = job.result() if not job.cancelled() else ({"state": "unavailable"}, 503)
        else:
            body, status = {"state": "unavailable"}, 503
            if operation == "send" and scope["method"] == "POST" and not progress[0]:
                body["effect"] = "not_started"
        if status == 204:
            await Response(status_code=204, headers={**headers,
                "Access-Control-Allow-Methods": "POST",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Claudlobby-Owner",
                "Vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"})(scope, receive, send)
        else:
            await JSONResponse(body, status, headers=headers)(scope, receive, send)
