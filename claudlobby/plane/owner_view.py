"""Protected canonical Plane reads for the owner service.

The connected adapter supplies the trusted verifier and admission. The gate owns
fresh admission before the response and its body; it never creates identity or
grants. Only finite API data reads reserve shared capacity; everything else stays
on this same gate without competing for data slots.
"""

from pathlib import Path
from typing import Awaitable, Callable

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..context import resolve_paths
from .finite_reads import finite_read
from .owner_source import admit_source, source_host_uid
from .owner_access import AccessDenied, AccessUnavailable, OwnerAccess, VerifiedReader


ReaderVerifier = Callable[[Scope], Awaitable[VerifiedReader]]
ReaderAdmission = Callable[[Scope, VerifiedReader, str], Awaitable[None]]


class _ReadStopped(Exception):
    """Unwind a protected response producer on access loss or completed HEAD."""


def _source_refusal(exc: BaseException) -> Exception | None:
    if isinstance(exc, (AccessDenied, AccessUnavailable)):
        return exc
    children = getattr(exc, "exceptions", ())
    if children:
        failures = [_source_refusal(child) for child in children]
        if all(failures):
            return next((f for f in failures if isinstance(f, AccessUnavailable)), failures[0])
    # Starlette wraps a handled stream error once headers were sent.
    cause = getattr(exc, "__cause__", None)
    return _source_refusal(cause) if cause is not None else None


def _is_read_stop(exc: BaseException) -> bool:
    # Older Starlette/AnyIO wraps exceptions from streaming task groups.
    if isinstance(exc, _ReadStopped):
        return True
    children = getattr(exc, "exceptions", ())
    return bool(children) and all(_is_read_stop(child) for child in children)


def _refusal(exc: Exception) -> JSONResponse:
    unavailable = isinstance(exc, AccessUnavailable)
    return JSONResponse(
        {"state": "unavailable" if unavailable else "denied",
         "remediation": "Owner access could not be verified." if unavailable
         else "A current owner read session is required."},
        status_code=503 if unavailable else 403,
        headers={"Cache-Control": "no-store"},
    )


class _OwnerReadGate:
    """Admits one reader before the response and again before every body message."""

    def __init__(self, app: ASGIApp, root: Path, verify_reader: ReaderVerifier, admit_reader: ReaderAdmission):
        self.app = app
        self.state = app.state
        self.root = root
        self.verify_reader = verify_reader
        self.admit_reader = admit_reader

    async def _admission(self, scope, reader):
        host_uid = await run_in_threadpool(source_host_uid, self.root)
        await self.admit_reader(scope, reader, host_uid)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if finite_read(scope):
            await self.state.finite_reads.run(self._serve, scope, receive, send)
        else:
            await self._serve(scope, receive, send)

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            reader = await self.verify_reader(scope)
            if not isinstance(reader, VerifiedReader):
                raise AccessDenied("unverified_reader")
            await self._admission(scope, reader)
        except (AccessDenied, AccessUnavailable) as exc:
            await _refusal(exc)(scope, receive, send)
            return
        # This factory grants reads only, including for future added routes.
        if scope["method"] not in {"GET", "HEAD"}:
            await JSONResponse({"state": "denied"}, status_code=405,
                               headers={"Allow": "GET, HEAD", "Cache-Control": "no-store"})(
                                   scope, receive, send)
            return

        pending_start = None
        started = False
        stopped = False
        event_stream = False

        async def end_refused(exc):
            if not started:
                await _refusal(exc)(scope, receive, send)
            elif event_stream:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            # Other started responses remain incomplete: a transport failure.

        async def guarded_send(message: Message) -> None:
            nonlocal pending_start, started, stopped, event_stream
            if stopped:
                raise _ReadStopped()
            if message["type"] == "http.response.start":
                # Hold headers until the first body is admitted. Only SSE may
                # end normally on refusal; preserve other response lengths.
                event_stream = any(k.lower() == b"content-type"
                                   and v.split(b";", 1)[0].strip().lower() == b"text/event-stream"
                                   for k, v in message.get("headers", []))
                removed = {b"cache-control"}
                if event_stream:
                    removed.add(b"content-length")
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() not in removed]
                pending_start = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
                return
            if message["type"] != "http.response.body":
                raise RuntimeError("unsupported protected response message")
            try:
                await self._admission(scope, reader)
            except (AccessDenied, AccessUnavailable) as exc:
                stopped = True
                await end_refused(exc)
                raise _ReadStopped() from None
            if not started:
                await send(pending_start)
                started = True
            await send(message)

        # Any file response must traverse guarded_send; no sendfile bypass.
        inner_scope = {**scope, "extensions": {
            key: value for key, value in scope.get("extensions", {}).items()
            if key not in {"http.response.pathsend", "http.response.zerocopysend"}
        }}
        try:
            await self.app(inner_scope, receive, guarded_send)
        except Exception as exc:
            if _is_read_stop(exc):
                return
            refusal = _source_refusal(exc)
            if refusal is None:
                raise
            await end_refused(refusal)


class OwnerReadApp:
    """The canonical view and its lifecycle. It answers no request itself.

    Every HTTP read goes through ``with_admission``, whose caller supplies the
    credential handling. The source root selects the authority; a request cannot
    do so.
    """

    def __init__(self, app: ASGIApp, root: Path):
        self.app = app
        self.state = app.state  # preserve begin_shutdown's existing lifecycle
        self.access = OwnerAccess(root)  # never initialize or repair on a read

    def with_admission(self, verify_reader: ReaderVerifier, admit_reader: ReaderAdmission) -> _OwnerReadGate:
        return _OwnerReadGate(self.app, self.access.root, verify_reader, admit_reader)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})


def create_owner_app(root: Path, *, sampler=None, package=None) -> OwnerReadApp:
    """The canonical view over an attested source, with refusals the gate can answer."""
    from .provider_signin import signin_told
    from .view import create_app

    paths = resolve_paths(root=root, package=package)
    access = OwnerAccess(paths.root)
    def admit_connection(conn):
        admit_source(conn, source_host_uid(paths.root))

    view = create_app(paths.root, sampler=sampler, package=paths.package,
                      admit_connection=admit_connection,
                      claude=lambda: signin_told(access, paths.package.installation))

    # Prevent FastAPI's default error middleware from emitting a 500 body
    # before the outer gate receives an admission exception. All ordinary
    # refusals use the gate's generic response; stream failures unwind there.
    async def source_refused(request, exc):
        return _refusal(exc)

    view.add_exception_handler(AccessDenied, source_refused)
    view.add_exception_handler(AccessUnavailable, source_refused)
    return OwnerReadApp(view, paths.root)
