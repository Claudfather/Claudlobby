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
PUBLICATION_MAX_SECONDS = 24 * 60 * 60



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
    deadline = time.monotonic() + 1
    class HealthSocket(socket.socket):
        def recv_into(self, *args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self.settimeout(remaining)
            return super().recv_into(*args)
    with HealthSocket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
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
    if not now < until <= now + PUBLICATION_MAX_SECONDS:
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


def _owner_sock(selection):
    return Path(selection["home"]) / ".local/share/claudlobby-browser/data/state/owner/owner.sock"


def _approved_observation(selection):
    return publication_preflight.inspect_workspace_entry(_owner_sock(selection))


def _snapshot_digest(obs):
    return digest([obs.node, obs.daemon, obs.etag, obs.config])


def _worker_gone(unit):
    return (unit.get("LoadState") in ("loaded", "not-found")
            and unit.get("ActiveState") in ("inactive", "failed") and unit.get("MainPID") == "0")


def _current_publisher(selection):
    found = []
    for path in STORE.glob("*.json"):
        if not valid_uuid(path.stem):
            continue
        candidate = load(path.stem)
        if (candidate["proposal"]["kind"] != "workspace-entry-publish" or
                candidate["selection"] != selection or candidate["state"] != "running"):
            continue
        generation = candidate.get("invocation_id")
        unit = unit_state(unit_name(path.stem))
        if (candidate["state"] == "running" and candidate.get("publication", {}).get("state") in ("publishing", "published")
                and candidate["dispatch"]["boot_id"] == boot_id()
                and generation and generation == unit.get("InvocationID") and unit.get("ActiveState") == "active"):
            found.append({"request_id": path.stem, "invocation_id": generation, "state": "active"})
        elif (candidate.get("publication", {}).get("state") in ("publishing", "published")
                and candidate["dispatch"]["boot_id"] == boot_id()
                and _receipt_pin(path.stem).is_socket() and _worker_gone(unit)):
            found.append({"request_id": path.stem, "invocation_id": generation, "state": "orphan"})
    if len(found) != 1:
        raise PublicationRefused("publication_receipt_requires_inspection")
    return found[0]


def publication_plan(kind, selection, bound):
    plan = {"kind": kind, "binding": bound}
    if kind == "workspace-entry-unpublish":
        plan.update(target=_current_publisher(selection), disclosure="Stop this exact foreground workspace publication.")
    else:
        require_unpublished()
        observation = _approved_observation(selection)
        if observation.node[1:] != (selection["node_key"], bound["dns"]):
            raise PublicationRefused("native_state_changed")
        # Check the root-installed entry unit matches the reviewed selected account.
        name = "claudlobby-workspace-read-entry.service"
        path = UNIT_DIR / name
        trusted_parents(path)
        if read_file(path, mode=0o644) != unit_plan(selection)[name]:
            raise PublicationRefused("entry_unit_unavailable")
        generation, pid = _entry_generation(unit_state)
        plan.update(snapshot_digest=_snapshot_digest(observation), native_identity=digest([observation.daemon, observation.node]), entry_generation=[generation, pid],
                    max_seconds=PUBLICATION_MAX_SECONDS,
                    disclosure="Publish only this computer's authenticated read listener on HTTPS port 8443 until removed after the phone test, for up to 24 hours.")
    return plan


def _publication_mark(record, action, session, pin_identity):
    lock = lock_store(blocking=True)
    try:
        current = load(record["request_id"])
        require(current["state"] == "running" and current["invocation_id"] == record["invocation_id"]
                and not current.get("publication_stop"), "worker_receipt_changed")
        current["publication"] = {"state": action, "session": session, "inode": list(pin_identity)}
        save(current)
    finally:
        os.close(lock)


def publication_worker(record, api):
    selection = record["selection"]
    proposal = record["proposal"]
    if proposal["kind"] == "workspace-entry-unpublish":
        target = proposal["target"]
        lock = lock_store(blocking=True)
        try:
            require(_current_publisher(selection) == target, "publisher_changed")
            original = load(target["request_id"])
            if target["state"] == "orphan":
                verified = _approved_observation(selection)
                require(digest([verified.daemon, verified.node]) == original["proposal"]["native_identity"], "native_state_changed")
                retire_orphaned_publication_pin(publication_preflight, _owner_sock(selection), verified,
                    lambda: binding(selection, api) == proposal["binding"],
                    lambda: _worker_gone(unit_state(unit_name(target["request_id"]))),
                    target["request_id"], original["publication"]["inode"])
                return
            require(not original.get("publication_stop"), "publisher_changed")
            original["publication_stop"] = record["request_id"]
            save(original)
        finally:
            os.close(lock)
        # The receipt-bound worker closes its own watch. Never select a PID to kill.
        for _ in range(24):
            original = load(target["request_id"])
            if original["state"] in ("completed", "failed_partial") and original.get("publication_stop") == record["request_id"]:
                require_unpublished()
                obs = _approved_observation(selection)
                require(digest([obs.daemon, obs.node]) == original["proposal"]["native_identity"], "native_state_changed")
                return
            time.sleep(.5)
        raise PublicationRefused("publication_teardown_unconfirmed")

    require(publication_plan(proposal["kind"], selection, binding(selection, api)) == proposal, "proposal_changed")
    approved = _approved_observation(selection)
    require(_snapshot_digest(approved) == proposal["snapshot_digest"], "proposal_changed")
    def stable():
        daemon, _, profile = publication_preflight._get("profiles/current", time.monotonic() + 3)
        return (daemon == approved.daemon and type(profile) is dict
                and profile.get("ID") == selection["profile_id"]
                and digest(profile) == proposal["binding"]["profile_digest"])
    def unit(name):
        current = unit_state(name)
        expected_id, expected_pid = proposal["entry_generation"]
        require((current.get("InvocationID"), current.get("MainPID")) == (expected_id, str(expected_pid)), "entry_unit_changed")
        return current
    def held():
        if load(record["request_id"]).get("publication_stop"):
            raise PublicationRefused("publication_stopped")
        return stable()
    require(proposal["max_seconds"] == PUBLICATION_MAX_SECONDS, "publication_deadline_refused")
    remaining = min(PUBLICATION_MAX_SECONDS, record["dispatch"]["submitted_at"] + PUBLICATION_MAX_SECONDS - time.time())
    require(remaining > 0, "publication_deadline_refused")
    try:
        run_publication(publication_preflight, _owner_sock(selection), approved, selection["uid"], unit, held,
                        lambda *args: _publication_mark(record, *args), time.monotonic() + remaining, record["request_id"])
    except PublicationRefused as exc:
        if str(exc) != "publication_stopped":
            raise
    # The daemon may process watch disconnect just after the Unix stream closes.
    for _ in range(10):
        try:
            confirm_unpublication(publication_preflight, _owner_sock(selection), approved, stable)
            return
        except publication_preflight.PreflightRefused as exc:
            if str(exc) != "occupied_8443":
                raise
            time.sleep(.2)
    raise PublicationRefused("publication_teardown_unconfirmed")
