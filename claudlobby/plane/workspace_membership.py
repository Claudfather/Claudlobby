"""One workspace's narrow peer display read on its dedicated native daemon."""

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import httpx
from starlette.responses import JSONResponse, Response

from .owner_access import AccessDenied, AccessUnavailable
from .owner_connector import ConnectorPeer
from .owner_connector_observation import _private_socket
from .owner_ingress import NativePrincipalResolver
from .owner_workspace_http import _header
from .owner_workspace_jwks import WorkspaceKeyset
from .workspace_assertion import AssertionUnavailable, _KID, _canonical_uuid, _origin, _public_keys, _unique_object


PATH = "/api/workspace/network"
INTROSPECTION_PATH = "/api/workspace/network-ticket"
_MAX_ACTIVE = 8
_INTROSPECTION_TIMEOUT = 3
_BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
PURPOSE = "claudfather-workspace-network-read-v1"
TIMES = {"iat", "nbf", "exp"}
MAX_TICKET = 8192
MAX_PEERS = 64
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


@dataclass(frozen=True)
class Attachment:
    issuer: str
    subject: str
    workspace_id: str
    attachment_id: str
    generation: str
    service_origin: str

    def __post_init__(self):
        if not all(_origin(origin, False) for origin in (self.issuer, self.service_origin)):
            raise ValueError("invalid attachment origin")
        if self.issuer == self.service_origin or not all(_canonical_uuid(v) for v in (
                self.subject, self.workspace_id, self.attachment_id, self.generation)):
            raise ValueError("invalid attachment identity")


def _verify(ticket, jwks, expected):
    import jwt

    refused = AccessDenied("workspace_membership_refused")
    if type(ticket) is not str or not ticket.isascii() or not 1 <= len(ticket) <= MAX_TICKET:
        raise refused
    fixed = {
        "iss": expected.issuer, "sub": expected.subject, "workspace_id": expected.workspace_id,
        "attachment_id": expected.attachment_id, "generation": expected.generation,
        "aud": expected.service_origin + PATH, "purpose": PURPOSE,
    }
    fields = set(fixed) | TIMES | {"jti"}
    try:
        header = jwt.get_unverified_header(ticket)
        if (set(header) - {"alg", "kid", "typ"} or header.get("alg") != "EdDSA"
                or header.get("typ", "JWT") != "JWT" or not isinstance(header.get("kid"), str)
                or not _KID.fullmatch(header["kid"])):
            raise refused
        key = _public_keys(jwks, jwt).get(header["kid"])
        if key is None:
            raise refused
        claims = jwt.decode(ticket, key, algorithms=["EdDSA"], audience=fixed["aud"], issuer=fixed["iss"],
                            options={"require": sorted(fields), "strict_aud": True})
        if "sid" in claims:
            if not _canonical_uuid(claims["sid"]):
                raise refused
            json.loads(jwt.utils.base64url_decode(ticket.split(".")[1]), object_pairs_hook=_unique_object)
            fields.add("sid")
        if (set(claims) != fields or any(claims[key] != value for key, value in fixed.items())
                or not _canonical_uuid(claims["jti"])
                or not all(type(claims[key]) is int and 0 < claims[key] < 2**53 for key in TIMES)
                or claims["iat"] != claims["nbf"] or not 0 < claims["exp"] - claims["iat"] <= 30):
            raise refused
        return claims["exp"]
    except (jwt.PyJWTError, TypeError, ValueError, RecursionError):
        raise refused from None


def _peers(netmap, expected_node):
    # No cached or ambiguous map can establish attached membership.
    self_node = netmap.get("SelfNode")
    # An explicit null is the provider JSON encoding of an empty slice.
    peers = [] if "Peers" in netmap and netmap["Peers"] is None else netmap.get("Peers")
    if (netmap.get("Cached") is not False or type(self_node) is not dict
            or self_node.get("StableID") != expected_node or self_node.get("MachineAuthorized") is not True
            or self_node.get("Expired", False) is not False
            or netmap.get("TKAEnabled") is True and not self_node.get("KeySignature")
            or type(peers) is not list or len(peers) > MAX_PEERS):
        raise AccessUnavailable("workspace_visibility_unknown")
    self_user = self_node.get("User")
    known_owner = type(self_user) is int and 0 < self_user < 2**63
    rows = []
    for peer in peers:
        if type(peer) is not dict:
            raise AccessUnavailable("workspace_visibility_unknown")
        info = peer.get("Hostinfo")
        if type(info) is not dict or peer.get("Expired", False) is not False:
            continue
        dns_name = _canonical_dns(peer.get("Name"))
        name = dns_name.split(".", 1)[0] if dns_name else info.get("Hostname")
        os_name = info.get("OS")
        if type(name) is not str or not NAME.fullmatch(name) or os_name not in ("macOS", "linux"):
            continue
        try:
            peer_id = ConnectorPeer(peer.get("StableID")).node_id
        except ValueError:
            peer_id = None
        online = peer.get("Online")
        availability = "online" if online is True else "offline" if online is False else "unknown"
        ssh_keys = info.get("sshHostKeys")
        linux_ssh = (type(ssh_keys) is list and bool(ssh_keys)
                     and all(type(key) is str and bool(key.strip()) for key in ssh_keys))
        # The native setup selector requires the same user and an untagged
        # target. Native JSON omits Tags when the list is empty.
        user = peer.get("User")
        tags = peer.get("Tags", [])
        same_owner = known_owner and type(user) is int and user == self_user
        setup_eligible = (online is True and peer_id is not None and (os_name == "macOS" or linux_ssh)
                          and same_owner and type(tags) is list and not tags)
        rows.append({"name": name, "os": os_name, "availability": availability,
                     "dns_name": dns_name, "peer_id": peer_id, "setup_eligible": setup_eligible})
    return sorted(rows, key=lambda row: (row["name"], row["os"], row["dns_name"] or "", row["peer_id"] or ""))


def _canonical_dns(raw):
    if type(raw) is not str or not raw.isascii():
        return None
    name = raw.removesuffix(".").lower()
    if len(name) <= 253 and name.endswith(".ts.net") and _origin("https://" + name, False):
        return name
    return None


def _socket_identity(socket):
    try:
        _private_socket(socket)
        observed = socket.lstat()
        return (observed.st_dev, observed.st_ino, observed.st_uid)
    except OSError:
        raise AccessUnavailable("workspace_visibility_unknown") from None


async def native_membership(resolver, expected_node, socket_path):
    socket = Path(socket_path)
    if not socket.is_absolute() or resolver.socket_option != "--socket=" + str(socket):
        raise AccessDenied("workspace_membership_refused")

    async def read():
        identity = _socket_identity(socket)
        await resolver._realm()
        before = await resolver._command("status", "--json", "--peers=false")
        netmap = await resolver._command("debug", "netmap")
        after = await resolver._command("status", "--json", "--peers=false")
        await resolver._realm()
        if _socket_identity(socket) != identity:
            raise AccessUnavailable("workspace_visibility_unknown")
        # The daemon sets Self.Online from its active control map poll.
        # Running alone can retain an old map after the poll has disconnected.
        for status in (before, after):
            node = status.get("Self")
            if (status.get("BackendState") != "Running" or type(node) is not dict
                    or node.get("ID") != expected_node or node.get("Online") is not True):
                raise AccessUnavailable("workspace_visibility_unknown")
        return _peers(netmap, expected_node)

    return await resolver._bounded(read)


class AttachmentIntrospection:
    """Check current attachment at the fixed HTTPS website issuer."""

    path = INTROSPECTION_PATH

    def __init__(self, issuer, *, transport=None):
        if not _origin(issuer, False):
            raise ValueError("invalid workspace membership issuer")
        self._url = issuer + self.path
        self._transport = transport

    async def _head(self, ticket):
        # A fresh scoped client never reuses cookies set by a prior response.
        async with httpx.AsyncClient(
            verify=True, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(_INTROSPECTION_TIMEOUT),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            transport=self._transport,
        ) as client:
            async with client.stream("HEAD", self._url, headers={"Authorization": "Bearer " + ticket}) as response:
                if response.status_code == 403:
                    raise AccessDenied("workspace_membership_refused")
                directives = [value.strip().lower() for value in response.headers.get("cache-control", "").split(",")]
                if response.status_code != 204 or response.headers.get("location") is not None or "no-store" not in directives:
                    raise AccessUnavailable("workspace_membership_check_unavailable")

    async def __call__(self, ticket):
        try:
            await asyncio.wait_for(self._head(ticket), timeout=_INTROSPECTION_TIMEOUT)
        except (httpx.HTTPError, TimeoutError):
            raise AccessUnavailable("workspace_membership_check_unavailable") from None


class WorkspaceMembership:
    """ASGI read surface for one configured workspace attachment.

    The attachment owner configures its origins, native socket, stable node
    and workspace identity. Browser input supplies only the signed ticket.
    """

    def __init__(self, attachment, *, tailscale_binary, daemon_socket, stable_node,
                 keys=None, introspection=None, resolver=None, require_current_carrier=None):
        stable = ConnectorPeer(stable_node)
        if type(attachment) is not Attachment or not Path(daemon_socket).is_absolute():
            raise ValueError("invalid configured workspace membership receiver")
        self.attachment = attachment
        self._host = urlsplit(attachment.service_origin).netloc
        self._node = stable.node_id
        self.daemon_socket = Path(daemon_socket)
        self._keys = keys if keys is not None else WorkspaceKeyset(attachment.issuer)
        self._introspect = introspection if introspection is not None else AttachmentIntrospection(attachment.issuer)
        self._resolver = resolver if resolver is not None else NativePrincipalResolver(
            tailscale_binary=tailscale_binary, tailscale_socket=self.daemon_socket)
        self._active = 0
        self._require_current_carrier = require_current_carrier

    async def _read(self, ticket):
        expires = _verify(ticket, await self._keys.get(ticket), self.attachment)
        await self._introspect(ticket)
        if self._require_current_carrier is not None:
            await self._require_current_carrier()
        peers = await native_membership(self._resolver, self._node, self.daemon_socket)
        await self._introspect(ticket)
        if time.time() >= expires:
            raise AccessDenied("workspace_membership_refused")
        return {"peers": peers}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        headers = {"Cache-Control": "private, no-store", "Vary": "Origin",
                   "X-Content-Type-Options": "nosniff"}
        try:
            response = await self._response(scope, receive, headers)
        except AccessDenied:
            response = JSONResponse({"error": "Workspace network access refused."}, status_code=403, headers=headers)
        except (AccessUnavailable, AssertionUnavailable):
            response = JSONResponse({"error": "Workspace network visibility is unknown."}, status_code=503, headers=headers)
        await response(scope, receive, send)

    async def _empty_request(self, receive):
        # ASGI servers can represent an empty body as multiple empty frames.
        for _ in range(2):
            event = await receive()
            if event.get("type") != "http.request" or event.get("body"):
                break
            if not event.get("more_body"):
                return
        raise AccessDenied("workspace_membership_refused")

    async def _response(self, scope, receive, headers):
        if (scope.get("path") != PATH or scope.get("raw_path", PATH.encode()) != PATH.encode()
                or scope.get("query_string")):
            return Response(status_code=404, headers=headers)
        if (_header(scope, b"host") != self._host or _header(scope, b"origin") != self.attachment.issuer
                or any(_header(scope, key) is not None for key in (b"cookie", b"transfer-encoding"))
                or _header(scope, b"content-length") not in (None, "0")):
            raise AccessDenied("workspace_membership_refused")
        headers["Access-Control-Allow-Origin"] = self.attachment.issuer
        method = scope.get("method")
        authorization = _header(scope, b"authorization")
        if method == "OPTIONS":
            if (authorization is not None or _header(scope, b"access-control-request-method") != "GET"
                    or (_header(scope, b"access-control-request-headers") or "").lower() != "authorization"):
                raise AccessDenied("workspace_membership_refused")
            headers["Vary"] += ", Access-Control-Request-Method, Access-Control-Request-Headers"
            headers.update({"Access-Control-Allow-Methods": "GET", "Access-Control-Allow-Headers": "Authorization"})
            return Response(status_code=204, headers=headers)
        if method != "GET":
            return Response(status_code=405, headers={**headers, "Allow": "GET, OPTIONS"})
        match = _BEARER.fullmatch(authorization or "") if len(authorization or "") <= MAX_TICKET + 7 else None
        if match is None:
            raise AccessDenied("workspace_membership_refused")
        if self._active >= _MAX_ACTIVE:
            raise AccessUnavailable("workspace_membership_check_unavailable")
        self._active += 1
        try:
            try:
                await asyncio.wait_for(self._empty_request(receive), timeout=1)
            except TimeoutError:
                raise AccessDenied("workspace_membership_refused") from None
            return JSONResponse(await self._read(match[1]), headers=headers)
        finally:
            self._active -= 1
