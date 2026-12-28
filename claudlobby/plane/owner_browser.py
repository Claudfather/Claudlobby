"""The owner service: which address each configured door answers.

Requires a trusted identity verifier and configured external HTTPS origin. This
module authenticates nobody itself. Each door admits its own requests; the
backend/proxy trust boundary and local confirmation remain caller-owned. Public
are only the fixed line at ``/owner`` and the page of the window that takes a key,
with its program and its look: the same for everybody, and of no use without a
pass (``owner_key_window``). Every other screen is the website's. An address with
no door, whatever it carries, gets one fixed refusal.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
import re
from typing import Awaitable, Callable
from urllib.parse import urlsplit

from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from .owner_access import AccessDenied, PrincipalRef
from .owner_view import create_owner_app

PrincipalVerifier = Callable[[Scope], Awaitable[PrincipalRef]]
# The setup commands ask this address whether the service is up (host_owner_setup._ready), and a
# command and a running service may be of different versions: it keeps answering 200 with no session.
_ALIVE_PATH = "/owner"
ALIVE_LINE = b"This computer's private Claudlobby service is running.\n"
_ALIVE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; base-uri 'none'; object-src 'none'; form-action 'none'; "
        "frame-ancestors 'none'",
}


def _alive_response(scope: Scope) -> Response:
    """One fixed public line, independent of identity and authority state."""
    if scope.get("query_string"):
        return _response({"state": "denied"}, 403)
    if scope["method"] not in {"GET", "HEAD"}:
        response = _response({"state": "denied"}, 405)
        response.headers["Allow"] = "GET, HEAD"
        return response
    response = Response(ALIVE_LINE if scope["method"] == "GET" else b"",
                        media_type="text/plain", headers=_ALIVE_HEADERS)
    response.headers["Content-Length"] = str(len(ALIVE_LINE))
    return response


def _origin(value: str) -> tuple[str, str]:
    """Require canonical configuration; never normalize a request into trust."""
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (not isinstance(value, str) or parsed.scheme != "https" or not host
                or len(host) > 253 or not re.fullmatch(r"[a-z0-9.-]+", host)
                or any(not label or len(label) > 63 or label.startswith("-")
                       or label.endswith("-") for label in host.split("."))
                or parsed.username is not None or parsed.password is not None
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError
        port = parsed.port
        if port == 0:
            raise ValueError
        authority = host + (f":{port}" if port is not None and port != 443 else "")
        if value != "https://" + authority:
            raise ValueError
        return value, authority
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("a canonical external HTTPS origin is required") from exc


def _header(scope: Scope, name: bytes) -> str | None:
    values = [value for key, value in scope.get("headers", []) if key.lower() == name]
    if len(values) > 1:
        raise AccessDenied("ambiguous_browser_headers")
    try:
        return values[0].decode("ascii") if values else None
    except UnicodeError as exc:
        raise AccessDenied("invalid_browser_header") from exc


def _response(data: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


class _OwnerBrowser:
    def __init__(self, root: Path, verify_principal: PrincipalVerifier, expected_origin: str,
                 *, sampler=None, package=None, workspace_bootstrap=None, pairing_origin=None):
        if pairing_origin is not None and workspace_bootstrap is not None:
            raise ValueError("pairing mode cannot include workspace bootstrap")
        self.origin, self.authority = _origin(expected_origin)
        if not callable(verify_principal):
            raise ValueError("an explicit trusted principal verifier is required")
        self.read_app = create_owner_app(root, sampler=sampler, package=package)
        self.state = self.read_app.state
        self.access = self.read_app.access
        #: Every address this configuration answers, in the order they are tried; one that ends in
        #: "/" covers everything beneath it.
        self.routes = [(_ALIVE_PATH, self._alive)]
        self.workspace_bootstrap = None
        self.connected_reads = None
        self.connected_actions = None
        self.connected_setup = None
        self.key_windows = None
        self.pairing_bootstrap = None
        if pairing_origin is not None:
            from . import owner_pairing_http as pairing
            self.pairing_bootstrap = pairing.PairingBootstrapHTTP(self.access,
                origin=pairing_origin, authority=self.authority, verify_principal=verify_principal)
            self.routes.append((pairing.PATH, self.pairing_bootstrap))
        if workspace_bootstrap is not None:
            from . import owner_connected_actions_http as actions, owner_connected_http as reads
            from . import owner_key_window as keys
            from . import owner_setup_http as setup, owner_workspace_http as workspace
            from .sampler import team_live
            options = dict(config=workspace_bootstrap, authority=self.authority,
                           verify_principal=verify_principal)
            self.workspace_bootstrap = workspace.WorkspaceBootstrapHTTP(self.access, **options)
            self.connected_reads = reads.ConnectedReadHTTP(self.access, read_app=self.read_app, **options)
            self.connected_reads.keys = self.workspace_bootstrap.keys
            self.connected_actions = actions.ConnectedActionsHTTP(self.access, package=package, **options)
            self.connected_setup = setup.SetupHTTP(self.access,
                live=partial(team_live, self.read_app.app.state.sampler), **options)
            self.key_windows = keys.KeyWindows(self.access.root)
            self.key_pass, self.key_window = (door(self.access, windows=self.key_windows, **options)
                                              for door in (keys.KeyPassHTTP, keys.KeyWindowHTTP))
            self.routes += [(setup.PREFIX, self.connected_setup), (actions.PREFIX, self.connected_actions),
                            (keys.PASS_PATH, self.key_pass), (reads.PREFIX, self.connected_reads),
                            *((path, self.key_window) for path in keys.PAGE_PATHS),
                            *((path, self.workspace_bootstrap) for path in sorted(workspace.PATHS))]

    def _boundary(self, scope: Scope) -> None:
        if _header(scope, b"host") != self.authority:
            raise AccessDenied("wrong_browser_host")
        origin = _header(scope, b"origin")
        if origin is not None and origin != self.origin:
            raise AccessDenied("wrong_browser_origin")

    async def _alive(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            self._boundary(scope)
        except AccessDenied:
            response = _response({"state": "denied"}, 403)
        else:
            response = _alive_response(scope)
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            if scope["type"] == "lifespan" and (self.workspace_bootstrap is not None or self.pairing_bootstrap is not None):
                original_receive = receive
                async def receive():
                    message = await original_receive()
                    if message["type"] == "lifespan.shutdown":
                        if self.pairing_bootstrap is not None:
                            await self.pairing_bootstrap.shutdown()
                        if self.workspace_bootstrap is not None:
                            self.key_windows.stop()  # first, so that what was typed is gone whatever else takes its time
                            await self.key_pass.shutdown()
                            await self.key_window.shutdown()
                            await self.connected_setup.shutdown()
                            await self.connected_actions.shutdown()
                            await self.connected_reads.shutdown()
                            await self.workspace_bootstrap.shutdown()
                    return message
            await self.read_app(scope, receive, send)
            return
        path = scope["path"]
        for address, door in self.routes:
            if path == address or (address.endswith("/") and path.startswith(address)):
                await door(scope, receive, send)
                return
        await _response({"state": "denied"}, 403)(scope, receive, send)


def create_owner_browser_app(root: Path, *, verify_principal: PrincipalVerifier,
                             expected_origin: str, sampler=None, package=None, workspace_bootstrap=None,
                             pairing_origin=None):
    """The owner service's app: the fixed line at ``/owner``, and the doors this configuration opens.

    ``workspace_bootstrap`` opens the website's workspace link and its connected
    sessions, and the window that takes a key; ``pairing_origin`` opens only the start of pairing. With neither,
    only ``/owner`` answers. Never initializes authority or exposes local pairing
    confirmation, grants or revocation. The verifier must establish a PrincipalRef
    from trusted ingress, not cookie/query/header claims accepted here. The external
    HTTPS origin is explicit even when the trusted proxy forwards local HTTP.
    """
    return _OwnerBrowser(root, verify_principal, expected_origin, sampler=sampler,
                         package=package, workspace_bootstrap=workspace_bootstrap, pairing_origin=pairing_origin)
