"""Observe the fixed trial connector from its daemon and the owner's native WhoIs."""

import asyncio
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
import os
import re
import socket
import stat
import struct
import sys

from .owner_access import AccessDenied
from .owner_connector import ConnectorPeer
from .owner_ingress import NativePrincipalResolver

CONNECTOR_SOCKET = Path("/run/claudlobby-workspace-connector/tailscaled.sock")
CONNECTOR_TAG = "tag:claudlobby-workspace-connector"
_OWNER_SOCKET = Path("/var/run/tailscale/tailscaled.sock")
_BINARY = Path("/usr/bin/tailscale")


@dataclass(frozen=True)
class ConnectorObservation:
    peer: ConnectorPeer
    source: str


async def _observe(dedicated, native, *, carrier=False):
    status = await dedicated.server_status()
    owner_status = await native.server_status()
    try:
        node = status["Self"]
        peer = ConnectorPeer(node["ID"])
        owner = ConnectorPeer(owner_status["Self"]["ID"])
        tag = [] if carrier else [CONNECTOR_TAG]
        if (status["BackendState"] != "Running" or owner_status["BackendState"] != "Running"
                or peer == owner or node.get("Expired", False) is not False or node.get("Tags", []) != tag):
            raise ValueError
        addresses = node["TailscaleIPs"]
        if type(addresses) is not list or not 1 <= len(addresses) <= 32:
            raise ValueError
        if any(type(value) is not str or "%" in value for value in addresses):
            raise ValueError
        source = min((ip_address(value) for value in addresses), key=lambda ip: (ip.version, int(ip)))
    except (KeyError, TypeError, ValueError):
        raise AccessDenied("workspace_connector_identity_refused") from None
    if carrier:
        user, actual = await native.user_node(source)
        if type(node.get("UserID")) is not int or str(node["UserID"]) != user:
            raise AccessDenied("workspace_connector_identity_refused")
    else:
        actual = await native.tagged_peer(source, CONNECTOR_TAG)
    if actual != peer:
        raise AccessDenied("workspace_connector_identity_refused")
    return (user, peer.node_id) if carrier else ConnectorObservation(peer, str(source))


def _private_socket(path):
    # /run is a root-controlled Linux runtime directory. Its immediate child
    # may grant the selected account group traverse, but only its owner writes.
    directory = path.parent.lstat()
    endpoint = path.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o027
            or not stat.S_ISSOCK(endpoint.st_mode)):
        raise AccessDenied("workspace_connector_socket_refused")


def observe_connector(*, carrier=False):
    if sys.platform != "linux":
        raise AccessDenied("workspace_connector_identity_refused")
    _private_socket(CONNECTOR_SOCKET)
    dedicated = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=CONNECTOR_SOCKET)
    native = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=_OWNER_SOCKET)
    return asyncio.run(_observe(dedicated, native, carrier=carrier))


def observe_workspace_member(source):
    """Observe an untagged peer through the Linux target's native daemon."""
    if sys.platform != "linux":
        raise AccessDenied("workspace_connector_identity_refused")
    resolver = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=_OWNER_SOCKET)
    return asyncio.run(resolver.workspace_member(source))


def _login_socket_identity():
    if sys.platform != "linux":
        raise AccessDenied("workspace_connector_identity_refused")
    _private_socket(CONNECTOR_SOCKET)
    endpoint = CONNECTOR_SOCKET.lstat()
    uid = os.geteuid()
    if uid == 0 or endpoint.st_uid != uid or CONNECTOR_SOCKET.parent.lstat().st_uid != uid:
        raise AccessDenied("workspace_connector_socket_refused")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(2)
        peer.connect(str(CONNECTOR_SOCKET))
        pid, actual_uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if pid <= 0 or uid != actual_uid or not os.path.samefile(f"/proc/{pid}/exe", "/usr/sbin/tailscaled"):
        raise AccessDenied("workspace_connector_socket_refused")
    return endpoint.st_dev, endpoint.st_ino, pid


def _provider_url(url):
    return (type(url) is str and len(url) <= 2048 and
            re.fullmatch(r"https://(?:login|controlplane)\.tailscale\.com/a/[A-Za-z0-9_-]+", url))


async def _start_login(dedicated, *, carrier=False):
    from .owner_ingress import _ENV, _bounded_read, _stop

    tags = () if carrier else ("--advertise-tags=" + CONNECTOR_TAG,)
    args = ("up", "--json", "--timeout=8s", *tags, "--hostname=claudlobby-workspace-connector", "--accept-routes=false",
            "--accept-dns=false", "--shields-up=true", "--ssh=false")
    proc = await asyncio.create_subprocess_exec(dedicated.binary, dedicated.socket_option, *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=_ENV.copy(), start_new_session=True)
    tasks = [asyncio.create_task(_bounded_read(proc.stdout, 16384)),
             asyncio.create_task(_bounded_read(proc.stderr, 8192)), asyncio.create_task(proc.wait())]
    try:
        # The URL is read from fresh status. Child outputs are never relayed.
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _stop(proc, kill=proc.returncode is None)


async def _login_offer(dedicated, *, start, identity, carrier=False):
    from .owner_ingress import _CONTROL_URL

    check = await dedicated._bounded(lambda: dedicated._command("debug", "prefs"))
    if (check.get("ControlURL") not in ("", _CONTROL_URL)
            or carrier and check.get("AdvertiseTags") not in (None, [])):
        raise AccessDenied("workspace_connector_identity_refused")
    status = await dedicated._bounded(lambda: dedicated._command("status", "--json", "--peers=false"))
    if status.get("BackendState") == "Running":
        return "ready", None
    if status.get("BackendState") in ("Starting", "NeedsMachineAuth"):
        return "pending", None
    # Never reauthenticate a retained node, alter its preferences, or parse
    # provider output if a different machine already owns this local profile.
    node = status.get("Self")
    if status.get("BackendState") not in ("NoState", "NeedsLogin") or (node is not None and
            (type(node) is not dict or node.get("ID"))):
        raise AccessDenied("workspace_connector_login_unavailable")
    url = status.get("AuthURL")
    if url:
        tags = (None, []) if carrier else ([CONNECTOR_TAG],)
        if check.get("ControlURL") != _CONTROL_URL or check.get("AdvertiseTags") not in tags or not _provider_url(url):
            raise AccessDenied("workspace_connector_login_unavailable")
        return "approval", url
    if not start:
        return "new", None
    if _login_socket_identity() != identity:
        raise AccessDenied("workspace_connector_socket_refused")
    await _start_login(dedicated, carrier=carrier)
    state, url = await _login_offer(dedicated, start=False, identity=identity, carrier=carrier)
    if state == "new":
        raise AccessDenied("workspace_connector_login_unavailable")
    return state, url


def connector_login_offer(*, start=False, carrier=False):
    identity = _login_socket_identity()
    dedicated = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=CONNECTOR_SOCKET)
    result = asyncio.run(_login_offer(dedicated, start=start, identity=identity, carrier=carrier))
    if _login_socket_identity() != identity:
        raise AccessDenied("workspace_connector_socket_refused")
    return result
