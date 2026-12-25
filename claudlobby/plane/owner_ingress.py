"""Opt-in Tailscale Serve identity adapter for a private Unix HTTP socket.

This is NOT a verifier for TCP, arbitrary forwarded headers, or the normal
Plane view. Its caller must contain the backend socket in a private, owned
0700 directory and run uvicorn with proxy_headers=False. Serve must overwrite
X-Forwarded-For. A None ASGI client is a necessary UDS check, not peer
authentication; same-UID/root adversaries remain outside this boundary.

The configured native CLI talks to its local daemon; no HTTP API, login name,
email, browser credential, or long-lived identity/realm cache is used here.
``account`` alone reads a login name, for a person at this computer's own
terminal to recognise; nothing is decided by it.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import stat

from ..stdio_json import unique_object
from .owner_access import AccessDenied, AccessUnavailable, PrincipalRef

_CONTROL_URL = "https://controlplane.tailscale.com"
_NAMESPACE = "tailscale:controlplane.tailscale.com"
_MAX_OUTPUT = 64 * 1024
_MAX_STDERR = 8 * 1024
_TIMEOUT_SECONDS = 5
_CONCURRENCY = 4
_MAX_PENDING = 32
# A read-only native macOS probe showed the bundled app selects GUI error
# output without TERM; fixed TERM=dumb returned JSON and official ControlURL.
# Select CLI mode explicitly without inheriting terminal or credential state.
_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C", "TERM": "dumb"}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_OWN_NAME = re.compile(rf"{_LABEL}(?:\.{_LABEL})*\.ts\.net\.")


def _source_ip(scope) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if scope.get("type") != "http" or "client" not in scope or scope["client"] is not None:
        raise AccessDenied("owner_ingress_not_unix")
    headers = scope.get("headers", [])
    if any(key.lower() == b"tailscale-funnel-request" for key, _ in headers):
        raise AccessDenied("owner_ingress_funnel_refused")
    values = [value for key, value in headers if key.lower() == b"x-forwarded-for"]
    if len(values) != 1 or not 1 <= len(values[0]) <= 45:
        raise AccessDenied("owner_ingress_source_refused")
    try:
        value = values[0].decode("ascii")
        # No chains, ports, bracketed addresses, scopes, or whitespace repair.
        if value != value.strip() or any(char in value for char in ",%[]"):
            raise ValueError
        return ipaddress.ip_address(value)
    except (UnicodeError, ValueError):
        raise AccessDenied("owner_ingress_source_refused") from None


def _json_object(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (UnicodeError, ValueError, RecursionError):
        raise AccessUnavailable("owner_identity_response_unavailable") from None


def _human(whois: dict, source) -> PrincipalRef:
    node, user = whois.get("Node"), whois.get("UserProfile")
    if not isinstance(node, dict) or not isinstance(user, dict):
        raise AccessDenied("owner_identity_not_human")
    uid = user.get("ID")
    if type(uid) is not int or not 0 < uid < 2**63 or type(node.get("User")) is not int or node["User"] != uid:
        raise AccessDenied("owner_identity_not_human")
    # Captured human nodes omit Tags and Expired. Only an explicit empty tag
    # list / false expiry is equivalent; malformed values never become human.
    if node.get("Tags", []) != [] or node.get("Expired", False) is not False:
        raise AccessDenied("owner_identity_not_human")
    addresses = node.get("Addresses")
    if not isinstance(addresses, list) or not 1 <= len(addresses) <= 32:
        raise AccessDenied("owner_identity_source_mismatch")
    try:
        peers = []
        for address in addresses:
            if not isinstance(address, str) or '%' in address:
                raise ValueError
            peer = ipaddress.ip_interface(address)
            if peer.network.prefixlen != peer.max_prefixlen:
                raise ValueError
            peers.append(peer.ip)
        if source not in peers:
            raise ValueError
    except ValueError:
        raise AccessDenied("owner_identity_source_mismatch") from None
    return PrincipalRef(_NAMESPACE, str(uid))


def own_origin(status: dict) -> str | None:
    """This computer's own HTTPS address, from its native status; None unless it is signed in and online."""
    own = status.get("Self")
    if (status.get("BackendState") != "Running" or not isinstance(own, dict) or own.get("Online") is not True
            or own.get("Expired", False) is not False):
        return None
    name = own.get("DNSName")
    if not isinstance(name, str) or _OWN_NAME.fullmatch(name) is None:
        return None
    return "https://" + name[:-1]


async def _bounded_read(stream, limit: int) -> bytes:
    output = bytearray()
    while True:
        chunk = await stream.read(min(4096, limit + 1 - len(output)))
        if not chunk:
            return bytes(output)
        output.extend(chunk)
        if len(output) > limit:
            raise AccessUnavailable("owner_identity_output_unavailable")


async def _stop(proc, *, kill: bool) -> None:
    # A new process group belongs solely to this invocation. Kill it on timeout,
    # overflow or cancellation, including a child holding stdout/stderr open.
    try:
        if kill:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # macOS can report EPERM for an already-disappeared group.
                # A still-running owned parent must be killed independently.
                if proc.returncode is None:
                    proc.kill()
            # The parent may have exited before a descendant. Discard killed
            # pipes to EOF with bounded memory and a separate cleanup deadline.
            async def drain(stream):
                while await stream.read(4096):
                    pass
            await asyncio.wait_for(asyncio.gather(proc.wait(), drain(proc.stdout), drain(proc.stderr)), 1)
        else:
            await proc.wait()
    except (OSError, asyncio.TimeoutError):
        raise AccessUnavailable("owner_identity_cleanup_unavailable") from None
    finally:
        # asyncio Process has no public close API. Close only this invocation's
        # owned transport while its event loop is alive, including when EOF
        # cannot arrive; no listener or unrelated process is touched.
        proc._transport.close()


class NativePrincipalResolver:
    """Bounded native identity policy shared by explicit source adapters.

    Absolute native executable configuration is operator authority. This class
    does not discover binaries, configure Serve, allowlist owners, initialize
    grants, or prove daemon/socket reachability. Pairing policy remains separate.
    Each admission checks the daemon's exact official realm before AND after
    WhoIs; unsupported realms never reuse the official principal namespace.
    """

    def __init__(self, *, tailscale_binary: Path, tailscale_socket: Path | None = None):
        try:
            binary = Path(tailscale_binary)
            if not binary.is_absolute() or not stat.S_ISREG(binary.stat().st_mode) or not os.access(binary, os.X_OK):
                raise ValueError
        except (TypeError, ValueError, OSError):
            raise ValueError("an absolute configured native Tailscale executable is required") from None
        self.binary = str(binary)
        if tailscale_socket is not None:
            socket = Path(tailscale_socket)
            if not socket.is_absolute():
                raise ValueError("an absolute native Tailscale control socket is required")
            self.socket_option = "--socket=" + str(socket)
        else:
            self.socket_option = None
        self._slots = asyncio.BoundedSemaphore(_CONCURRENCY)
        self._pending = 0

    async def _command(self, *args: str) -> dict:
        proc = None
        tasks = []
        io_complete = False
        try:
            options = (self.socket_option,) if self.socket_option is not None else ()
            starting = asyncio.ensure_future(asyncio.create_subprocess_exec(self.binary, *options, *args,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=_ENV.copy(), start_new_session=True))
            try:
                proc = await asyncio.shield(starting)
            except asyncio.CancelledError:
                # The start is let end, so that there is a process to end below; then the cancel goes on.
                with contextlib.suppress(OSError):
                    proc = await starting
                raise
            tasks = [asyncio.create_task(_bounded_read(proc.stdout, _MAX_OUTPUT)),
                     asyncio.create_task(_bounded_read(proc.stderr, _MAX_STDERR)),
                     asyncio.create_task(proc.wait())]
            output, _, returncode = await asyncio.gather(*tasks)
            io_complete = True
            if returncode != 0:
                raise AccessUnavailable("owner_identity_lookup_unavailable")
            return _json_object(output)
        except OSError:
            raise AccessUnavailable("owner_identity_lookup_unavailable") from None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if proc is not None:
                # Shield cleanup so cancellation cannot leave an owned process
                # running or hold a concurrency slot after this admission exits.
                cleanup = asyncio.create_task(_stop(proc, kill=not io_complete))
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                    raise

    async def _realm(self) -> None:
        prefs = await self._command("debug", "prefs")
        if prefs.get("ControlURL") != _CONTROL_URL:
            raise AccessDenied("owner_identity_control_refused")

    async def _who(self, source) -> tuple[PrincipalRef, dict]:
        await self._realm()
        whois = await self._command("whois", "--json", "--proto=tcp", str(source))
        identity = _human(whois, source)
        await self._realm()
        return identity, whois["UserProfile"]

    async def _admit(self, source) -> PrincipalRef:
        return (await self._who(source))[0]

    async def _bounded(self, lookup):
        # Reservation does not yield: active + queued work is bounded on this
        # event loop. The deadline includes waiting for one of four CLI slots.
        if self._pending >= _MAX_PENDING:
            raise AccessUnavailable("owner_identity_busy")
        self._pending += 1

        async def queued_admission():
            async with self._slots:
                return await lookup()

        try:
            return await asyncio.wait_for(queued_admission(), timeout=_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise AccessUnavailable("owner_identity_lookup_unavailable") from None
        finally:
            self._pending -= 1

    async def resolve(self, source) -> PrincipalRef:
        if not isinstance(source, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            raise AccessDenied("owner_identity_source_refused")
        return await self._bounded(lambda: self._admit(source))

    async def account(self, source) -> tuple[PrincipalRef, str]:
        """The person behind ``source``, and the login name that Tailscale gives for them in the same answer."""
        person, profile = await self._bounded(lambda: self._who(source))
        name = profile.get("LoginName")
        return person, name if isinstance(name, str) else ""

    async def server_status(self):
        async def inspect():
            await self._realm()
            # Only Self and BackendState are read; a tailnet's peer list could pass
            # the 64 KiB output cap and refuse every SSH-carried operation.
            value = await self._command("status", "--json", "--peers=false")
            await self._realm()
            return value
        return await self._bounded(inspect)


class ServePrincipalVerifier(NativePrincipalResolver):
    """The unchanged private-UDS/XFF transport boundary; never an SSH adapter."""
    async def __call__(self, scope) -> PrincipalRef:
        return await self.resolve(_source_ip(scope))
