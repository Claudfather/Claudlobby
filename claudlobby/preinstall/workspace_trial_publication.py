"""Foreground lease body for a receipt-bound Linux SYSTEM worker. No public CLI."""

from contextlib import contextmanager
from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import struct
import time
from uuid import UUID


_TRIAL_ENTRY = Path("/run/claudlobby-workspace-read-entry/entry.sock")
_TRIAL_PIN_DIR = Path("/run/claudlobby-workspace-publication")



class PublicationRefused(ValueError):
    pass


def _receipt_pin(request_id):
    if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
        raise PublicationRefused("invalid_publication_receipt")
    return _TRIAL_PIN_DIR / (request_id + ".sock")


def require_unpublished():
    if os.path.lexists(_TRIAL_PIN_DIR):
        raise PublicationRefused("publication_receipt_requires_inspection")


def _entry_generation(inspect_unit):
    unit = inspect_unit("claudlobby-workspace-read-entry.service")
    if (unit.get("LoadState") != "loaded" or unit.get("ActiveState") != "active"
            or unit.get("SubState") != "running" or unit.get("DropInPaths") != ""
            or unit.get("FragmentPath") != "/etc/systemd/system/claudlobby-workspace-read-entry.service"
            or not re.fullmatch("[0-9a-f]{32}", unit.get("InvocationID", ""))
            or not re.fullmatch("[1-9][0-9]*", unit.get("MainPID", ""))):
        raise PublicationRefused("entry_unit_unavailable")
    return unit["InvocationID"], int(unit["MainPID"])


def _check_listener(pin, uid, pid, authority):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        sock.connect(str(pin))
        peer_pid, peer_uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if (peer_pid, peer_uid) != (pid, uid):
            raise PublicationRefused("entry_listener_changed")
        client = http.client.HTTPConnection("localhost")
        client.sock = sock
        client.request("POST", "/api/workspace-entry/enrollment", body=b"", headers={"Host": authority})
        with client.getresponse() as response:
            if (response.status != 403 or response.getheader("Cache-Control") != "private, no-store"
                    or response.read(65) != b'{"state":"denied"}'):
                raise PublicationRefused("entry_listener_unavailable")


@contextmanager
def _pinned_listener(pin, uid, authority, inspect_unit):
    generation = _entry_generation(inspect_unit)
    directory = _TRIAL_ENTRY.parent.lstat()
    source = _TRIAL_ENTRY.lstat()
    if (os.geteuid() != 0 or uid <= 0 or not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != uid or stat.S_IMODE(directory.st_mode) != 0o700
            or not stat.S_ISSOCK(source.st_mode) or source.st_uid != uid
            or stat.S_IMODE(source.st_mode) != 0o600):
        raise PublicationRefused("entry_listener_changed")
    # mkdir is the exclusive lease. Never reuse a pin left by another invocation.
    _TRIAL_PIN_DIR.mkdir(mode=0o700)
    try:
        os.link(_TRIAL_ENTRY, pin, follow_symlinks=False)
        try:
            def check():
                if (not os.path.samestat(source, pin.lstat()) or
                        not os.path.samestat(source, _TRIAL_ENTRY.lstat()) or
                        _entry_generation(inspect_unit) != generation):
                    raise PublicationRefused("entry_listener_changed")
                _check_listener(pin, uid, generation[1], authority)
            check()
            yield check
        finally:
            pin.unlink()
    finally:
        _TRIAL_PIN_DIR.rmdir()


def _public_mapping(authority, pin):
    return {"TCP": {"8443": {"HTTPS": True}},
            "Web": {authority: {"Handlers": {"/": {"Proxy": "unix:" + str(pin)}}}},
            "AllowFunnel": {authority: True}}


@contextmanager
def _stop_publication_on_signal():
    def stop(_signal, _frame):
        raise PublicationRefused("publication_stopped")
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_publication(preflight, owner_socket, approved, uid, inspect_unit, profile_matches, record, until, request_id):
    """Called only inside the one-shot root receipt worker.

    approved is the reviewed preflight Observation. profile_matches checks the
    receipt's retained native profile. record durably saves the session before
    POST and the observed result afterwards. An unknown outcome never retries.
    until is the worker's bounded monotonic deadline, also enforced by systemd.
    """
    now = time.monotonic()
    pin = _receipt_pin(request_id)
    if not now < until <= now + 3600:
        raise PublicationRefused("publication_deadline_refused")
    if preflight.inspect_workspace_entry(owner_socket) != approved or not profile_matches():
        raise PublicationRefused("native_state_changed")
    authority = approved.node[2] + ":8443"
    end = lambda: min(until, time.monotonic() + 4)
    with _stop_publication_on_signal(), _pinned_listener(pin, uid, authority, inspect_unit) as check:
        with preflight.native_connection(end(), approved.daemon) as (watch, _):
            watch.request("GET", "/localapi/v0/watch-ipn-bus?mask=2")
            with watch.getresponse() as stream:
                if stream.status != 200:
                    raise PublicationRefused("native_watch_refused")
                first = stream.readline(8193)
                if len(first) > 8192 or not first.endswith(b"\n"):
                    raise PublicationRefused("native_watch_refused")
                session = json.loads(first, object_pairs_hook=preflight._object).get("SessionID")
                if not isinstance(session, str) or not re.fullmatch("[0-9a-f]{16}", session):
                    raise PublicationRefused("native_watch_refused")
                after = deepcopy(approved.config)
                foreground = after.setdefault("Foreground", {})
                if session in foreground:
                    raise PublicationRefused("native_watch_conflict")
                mapping = _public_mapping(authority, pin)
                foreground[session] = mapping
                info = pin.lstat()
                pin_identity = (info.st_dev, info.st_ino)
                record("publishing", session, pin_identity)
                if not profile_matches() or preflight.inspect_workspace_entry(owner_socket) != approved:
                    raise PublicationRefused("native_state_changed")
                check()
                with preflight.native_connection(end(), approved.daemon) as (client, _):
                    client.request("POST", "/localapi/v0/serve-config", body=json.dumps(after).encode("ascii"),
                                   headers={"If-Match": approved.etag, "Content-Type": "application/json"})
                    with client.getresponse() as response:
                        if response.status != 200:
                            raise PublicationRefused("native_publication_unconfirmed")
                confirmed = False
                while time.monotonic() < until:
                    native, _, status = preflight._get("status?peers=false", end())
                    if native != approved.daemon or preflight._node(status) != approved.node:
                        raise PublicationRefused("native_state_changed")
                    daemon, _, current = preflight._get("serve-config", end())
                    if (daemon != approved.daemon or not profile_matches()
                            or current.get("Foreground", {}).get(session) != mapping):
                        raise PublicationRefused("native_state_changed")
                    remainder = deepcopy(current)
                    del remainder["Foreground"][session]
                    preflight._routes(remainder, approved.node[2], owner_socket)
                    check()
                    if not confirmed:
                        if current != after:
                            raise PublicationRefused("native_publication_unconfirmed")
                        record("published", session, pin_identity)
                        confirmed = True
                    time.sleep(min(1, max(0, until - time.monotonic())))
                # Closing the watcher removes only this session's foreground config.


def confirm_unpublication(preflight, owner_socket, approved, profile_matches):
    """Observe cleanup; never POST a restoration of an earlier Serve configuration."""
    require_unpublished()
    if not profile_matches():
        raise PublicationRefused("native_state_changed")
    current = preflight.inspect_workspace_entry(owner_socket)
    if current.daemon != approved.daemon or current.node != approved.node:
        raise PublicationRefused("native_state_changed")


def retire_orphaned_publication_pin(preflight, owner_socket, approved, profile_matches,
                                    instance_is_gone, request_id, pin_identity):
    """Reconcile a killed worker from its original root receipt. Never stop or replay it."""
    pin = _receipt_pin(request_id)
    if not instance_is_gone() or not profile_matches():
        raise PublicationRefused("publication_receipt_requires_inspection")
    current = preflight.inspect_workspace_entry(owner_socket)
    if current.node != approved.node or current.daemon != approved.daemon:
        raise PublicationRefused("native_state_changed")
    if not os.path.lexists(_TRIAL_PIN_DIR):
        return
    directory = _TRIAL_PIN_DIR.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0
            or stat.S_IMODE(directory.st_mode) != 0o700 or list(_TRIAL_PIN_DIR.iterdir()) != [pin]):
        raise PublicationRefused("publication_receipt_requires_inspection")
    info = pin.lstat()
    if not stat.S_ISSOCK(info.st_mode) or tuple(pin_identity) != (info.st_dev, info.st_ino):
        raise PublicationRefused("publication_receipt_requires_inspection")
    pin.unlink()
    _TRIAL_PIN_DIR.rmdir()
