"""Observe the fixed trial connector from its daemon and the owner's native WhoIs."""

import asyncio
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
import stat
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


async def _observe(dedicated, native):
    status = await dedicated.server_status()
    owner_status = await native.server_status()
    try:
        node = status["Self"]
        peer = ConnectorPeer(node["ID"])
        owner = ConnectorPeer(owner_status["Self"]["ID"])
        if (status["BackendState"] != "Running" or owner_status["BackendState"] != "Running"
                or peer == owner or node.get("Expired", False) is not False or node["Tags"] != [CONNECTOR_TAG]):
            raise ValueError
        addresses = node["TailscaleIPs"]
        if type(addresses) is not list or not 1 <= len(addresses) <= 32:
            raise ValueError
        if any(type(value) is not str or "%" in value for value in addresses):
            raise ValueError
        source = min((ip_address(value) for value in addresses), key=lambda ip: (ip.version, int(ip)))
    except (KeyError, TypeError, ValueError):
        raise AccessDenied("workspace_connector_identity_refused") from None
    actual = await native.tagged_peer(source, CONNECTOR_TAG)
    if actual != peer:
        raise AccessDenied("workspace_connector_identity_refused")
    return ConnectorObservation(peer, str(source))


def _private_socket(path):
    # /run is a root-controlled Linux runtime directory. Its immediate child
    # may grant the selected account group traverse, but only its owner writes.
    directory = path.parent.lstat()
    endpoint = path.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o027
            or not stat.S_ISSOCK(endpoint.st_mode)):
        raise AccessDenied("workspace_connector_socket_refused")


def observe_connector():
    if sys.platform != "linux":
        raise AccessDenied("workspace_connector_identity_refused")
    _private_socket(CONNECTOR_SOCKET)
    dedicated = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=CONNECTOR_SOCKET)
    native = NativePrincipalResolver(tailscale_binary=_BINARY, tailscale_socket=_OWNER_SOCKET)
    return asyncio.run(_observe(dedicated, native))
