"""Read the installed Linux owner's original SYSTEM Tailscale ingress."""
from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import json
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import time
from urllib.parse import parse_qs

if "native_versions" not in globals():  # the sealed SYSTEM artifact supplies its own sealed copy
    from . import native_versions

_SYSTEM_SOCKET = Path("/run/tailscale/tailscaled.sock")
_BODY_LIMIT = 262144
_CAP_PORTS = "https://tailscale.com/cap/funnel-ports"
_PORT = re.compile(r"[1-9][0-9]{0,4}")
_HOST_PORT = re.compile(r"[A-Za-z0-9.-]+:[1-9][0-9]{0,4}")


class PreflightRefused(Exception):
    pass


@dataclass(frozen=True, repr=False)
class Observation:
    """Internal CAS inputs. Public status deliberately omits these values."""

    node: tuple[str, str, str]
    daemon: tuple[int, int, int, str]
    etag: str
    config: dict


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise PreflightRefused("native_api_unavailable")
    return value


def _generation(connection, socket_info):
    pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 0 or pid <= 1:
        raise PreflightRefused("native_api_unavailable")
    # Field 22 after pid and comm. The latter can contain space and parentheses.
    proc = Path("/proc") / str(pid) / "stat"
    with proc.open("rb") as stream:
        started = stream.read(8192).rsplit(b") ", 1)[-1].split()[19].decode("ascii")
    if not started.isdecimal():
        raise PreflightRefused("native_api_unavailable")
    return socket_info.st_dev, socket_info.st_ino, pid, started


@contextmanager
def native_connection(end, expected_daemon=None):
    def remaining():
        timeout = end - time.monotonic()
        if timeout <= 0:
            raise TimeoutError
        return timeout

    class BoundedSocket(socket.socket):
        def recv_into(self, *args):
            self.settimeout(remaining())
            return super().recv_into(*args)

    for parent in _SYSTEM_SOCKET.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PreflightRefused("native_api_unavailable")
    info = _SYSTEM_SOCKET.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0:
        raise PreflightRefused("native_api_unavailable")

    with BoundedSocket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(remaining())
        connection.connect(str(_SYSTEM_SOCKET))
        daemon = _generation(connection, info)
        client = http.client.HTTPConnection("local-tailscaled.sock")
        client.sock = connection
        if expected_daemon is not None and daemon != expected_daemon:
            raise PreflightRefused("native_state_changed")
        yield client, daemon
        current = _SYSTEM_SOCKET.lstat()
        if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise PreflightRefused("native_state_changed")


def _get(endpoint, end):
    with native_connection(end) as (client, daemon):
        client.request("GET", "/localapi/v0/" + endpoint)
        with client.getresponse() as response:
            raw = response.read(_BODY_LIMIT + 1)
            if response.status != 200 or len(raw) > _BODY_LIMIT:
                raise PreflightRefused("native_api_unavailable")
            etags = response.headers.get_all("ETag", [])
            if len(etags) > 1:
                raise PreflightRefused("native_api_unavailable")
            etag = etags[0] if etags else None
        return daemon, etag, json.loads(raw, object_pairs_hook=_object)



def _node(status, *, require_funnel=True):
    if (type(status) is not dict or status.get("BackendState") != "Running"
            or status.get("TUN") is not True or type(status.get("Self")) is not dict):
        raise PreflightRefused("native_not_running")
    if not native_versions.qualified(status.get("Version")):
        raise PreflightRefused("native_version_unqualified")
    own = status["Self"]
    ident, key, dns = (own.get(field) for field in ("ID", "PublicKey", "DNSName"))
    if (not all(isinstance(item, str) and item for item in (ident, key, dns))
            or not re.fullmatch(r"nodekey:[0-9a-f]{64}", key)):
        raise PreflightRefused("native_identity_unavailable")
    dns = dns.removesuffix(".")
    caps, domains = own.get("CapMap"), status.get("CertDomains")
    if (not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,240}[a-z0-9])?\.ts\.net", dns)
            or type(domains) is not list or dns not in domains
            or type(caps) is not dict or "https" not in caps):
        raise PreflightRefused("native_https_capability_required")
    if not require_funnel:
        return ident, key, dns
    if "funnel" not in caps:
        raise PreflightRefused("native_funnel_capability_required")
    _check_port_capability(caps)
    return ident, key, dns


def _check_port_capability(caps):
    # Pinned ipn.CheckFunnelAccess reads Status.Self.CapMap, not legacy Capabilities.
    code = "native_funnel_8443_capability_required"
    attrs = [key for key in caps if key.startswith(_CAP_PORTS)]
    if len(attrs) != 1 or not attrs[0].startswith(_CAP_PORTS + "?") or "#" in attrs[0]:
        raise PreflightRefused(code)
    ports = parse_qs(attrs[0][len(_CAP_PORTS) + 1:], keep_blank_values=True).get("ports", [])
    if len(ports) != 1:
        raise PreflightRefused(code)
    allowed = False
    for spec in ports[0].split(","):
        if not re.fullmatch(r"[1-9][0-9]{0,4}(?:-[1-9][0-9]{0,4})?", spec):
            raise PreflightRefused(code)
        first, _, last = spec.partition("-")
        start, end = int(first), int(last or first)
        if not start <= end <= 65535:
            raise PreflightRefused(code)
        allowed |= start <= 8443 <= end
    if not allowed:
        raise PreflightRefused(code)


def _map(config, field, key_pattern=None):
    value = config.get(field)
    if value is None:
        return {}
    if type(value) is not dict or key_pattern and any(not key_pattern.fullmatch(key) for key in value):
        raise PreflightRefused("unknown_serve_schema")
    return value


def _routes(config, dns, owner_socket, *, relay_uid=None, require_private_owner=True):
    # Named Services use their own addresses; they do not occupy this node's port.
    keys = {"TCP", "Web", "AllowFunnel", "Services", "Foreground"}
    if config is None and not require_private_owner:
        return
    if config is None:
        raise PreflightRefused("private_owner_route_required")
    if type(config) is not dict or config.keys() - keys:
        raise PreflightRefused("unknown_serve_schema")
    foreground = _map(config, "Foreground")
    for background, listener in [(True, config), *((False, item) for item in foreground.values())]:
        if (type(listener) is not dict or listener.keys() - keys
                or not background and _map(listener, "Foreground")):
            raise PreflightRefused("unknown_serve_schema")
        tcp = _map(listener, "TCP", _PORT)
        web = _map(listener, "Web", _HOST_PORT)
        funnel = _map(listener, "AllowFunnel", _HOST_PORT)
        if any(type(enabled) is not bool for enabled in funnel.values()):
            raise PreflightRefused("unknown_serve_schema")
        if ("8443" in tcp or any(key.endswith(":8443") for key in web)
                or any(enabled and key.endswith(":8443") for key, enabled in funnel.items())):
            raise PreflightRefused("occupied_8443")
        if not require_private_owner:
            continue
        web_443 = {key: item for key, item in web.items() if key.endswith(":443")}
        if any(enabled and key.endswith(":443") for key, enabled in funnel.items()):
            raise PreflightRefused("private_owner_route_required")
        if background:
            route = tcp.get("443")
            targets = [str(owner_socket)]
            if type(relay_uid) is int and relay_uid > 0:
                targets.append(f"/run/claudlobby-owner-{relay_uid}.sock")
            matches = any(web_443 == {dns + ":443": {"Handlers": {"/": {"Proxy": "unix:" + target}}}}
                          for target in targets)
            if type(route) is not dict or route.keys() != {"HTTPS"} or route["HTTPS"] is not True or not matches:
                raise PreflightRefused("private_owner_route_required")
        elif "443" in tcp or web_443:
            raise PreflightRefused("private_owner_route_required")


def inspect_workspace_entry(owner_socket: Path, *, relay_uid=None, absence_only=False) -> Observation:
    """Check live eligibility. Enable must recheck and use the ETag for native CAS."""
    if not sys.platform.startswith("linux"):
        raise PreflightRefused("linux_required")
    end = time.monotonic() + 4
    try:
        daemon, _, status = _get("status?peers=false", end)
        node = _node(status, require_funnel=not absence_only)
        first = _get("serve-config", end)
        _, etag, config = first
        if not isinstance(etag, str) or not re.fullmatch(r"[!-~]{1,256}", etag):
            raise PreflightRefused("native_api_unavailable")
        _routes(config, node[2], owner_socket, relay_uid=relay_uid, require_private_owner=not absence_only)
        current, _, status = _get("status?peers=false", end)
        if current != daemon or _node(status, require_funnel=not absence_only) != node or first[0] != daemon or _get("serve-config", end) != first:
            raise PreflightRefused("native_state_changed")
        return Observation(node, daemon, etag, config)
    except (OSError, ValueError, IndexError, http.client.HTTPException, RecursionError):
        raise PreflightRefused("native_api_unavailable") from None
