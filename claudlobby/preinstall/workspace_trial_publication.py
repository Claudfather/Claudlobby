"""Foreground lease body for a receipt-bound Linux SYSTEM worker. No public CLI."""

from contextlib import contextmanager
from copy import deepcopy
import http.client
import json
import os
from pathlib import Path
import re
import select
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


def _wait_for_watch(notifications, until):
    # Only the initial notification carries the session used here. Drain the
    # remaining HTTP stream as opaque bytes to keep the provider watcher alive.
    deadline = min(until, time.monotonic() + 1)
    for _ in range(16):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([notifications], [], [], remaining)[0]:
            return
        if not notifications.recv(65536):
            raise PublicationRefused("native_watch_closed")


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
    if preflight.inspect_workspace_entry(owner_socket, relay_uid=uid) != approved or not profile_matches():
        raise PublicationRefused("native_state_changed")
    authority = approved.node[2] + ":8443"
    end = lambda: min(until, time.monotonic() + 4)
    with _stop_publication_on_signal(), _pinned_listener(pin, uid, authority, inspect_unit) as check:
        with preflight.native_connection(end(), approved.daemon) as (watch, _), watch.sock.dup() as notifications:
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
                if not profile_matches() or preflight.inspect_workspace_entry(owner_socket, relay_uid=uid) != approved:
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
                    read_deadline = time.monotonic() + 4
                    native, _, status = preflight._get("status?peers=false", read_deadline)
                    if native != approved.daemon or preflight._node(status) != approved.node:
                        raise PublicationRefused("native_state_changed")
                    daemon, _, current = preflight._get("serve-config", read_deadline)
                    if (daemon != approved.daemon or not profile_matches()
                            or current.get("Foreground", {}).get(session) != mapping):
                        raise PublicationRefused("native_state_changed")
                    remainder = deepcopy(current)
                    del remainder["Foreground"][session]
                    preflight._routes(remainder, approved.node[2], owner_socket, relay_uid=uid)
                    private_authority = approved.node[2] + ":443"
                    if remainder["Web"][private_authority] != approved.config["Web"][private_authority]:
                        raise PublicationRefused("native_state_changed")
                    check()
                    if not confirmed:
                        if current != after:
                            raise PublicationRefused("native_publication_unconfirmed")
                        record("published", session, pin_identity)
                        confirmed = True
                    _wait_for_watch(notifications, until)
                # Closing the watcher removes only this session's foreground config.


def confirm_unpublication(preflight, owner_socket, approved, profile_matches):
    """Observe cleanup; never POST a restoration of an earlier Serve configuration."""
    require_unpublished()
    if not profile_matches():
        raise PublicationRefused("native_state_changed")
    current = preflight.inspect_workspace_entry(owner_socket, absence_only=True)
    if current.daemon != approved.daemon or current.node != approved.node:
        raise PublicationRefused("native_state_changed")


def retire_orphaned_publication_pin(preflight, owner_socket, approved, profile_matches,
                                    instance_is_gone, request_id, pin_identity):
    """Reconcile a killed worker from its original root receipt. Never stop or replay it."""
    pin = _receipt_pin(request_id)
    if not instance_is_gone() or not profile_matches():
        raise PublicationRefused("publication_receipt_requires_inspection")
    current = preflight.inspect_workspace_entry(owner_socket, absence_only=True)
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
    return publication_preflight.inspect_workspace_entry(_owner_sock(selection), relay_uid=selection["uid"])


def _absence_observation(selection):
    return publication_preflight.inspect_workspace_entry(_owner_sock(selection), absence_only=True)


def _snapshot_digest(obs):
    return digest([obs.node, obs.daemon, obs.etag, obs.config])


def _worker_gone(unit):
    return (unit.get("LoadState") in ("loaded", "not-found")
            and unit.get("ActiveState") in ("inactive", "failed") and unit.get("MainPID") == "0")


def _current_publisher(selection, *, allow_absent=False):
    found = []
    for path in STORE.glob("*.json"):
        if not valid_uuid(path.stem):
            continue
        candidate = load(path.stem)
        if (candidate["proposal"]["kind"] != "workspace-entry-publish" or
                candidate["selection"] != selection):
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
    if not found and allow_absent:
        require_unpublished()
        observed = _absence_observation(selection)
        identity = digest([observed.daemon, observed.node])
        for path in STORE.glob("*.json"):
            if not valid_uuid(path.stem):
                continue
            prior = load(path.stem)
            if (prior["proposal"]["kind"] != "workspace-entry-publish" or prior["selection"] != selection
                    or prior["state"] == "planned"):
                continue
            if prior["state"] != "completed" and prior["proposal"]["native_identity"] != identity:
                raise PublicationRefused("native_state_changed")
            if not _worker_gone(unit_state(unit_name(path.stem))) or (
                    prior["state"] not in TERMINAL and not prior.get("invocation_id")
                    and prior["dispatch"]["boot_id"] == boot_id()):
                raise PublicationRefused("publication_receipt_requires_inspection")
        return {"state": "absent"}
    if len(found) != 1:
        raise PublicationRefused("publication_receipt_requires_inspection")
    return found[0]


def publication_plan(kind, selection, bound):
    plan = {"kind": kind, "binding": bound}
    if kind == "workspace-entry-unpublish":
        target = _current_publisher(selection, allow_absent=True)
        if target["state"] == "absent":
            observed = _absence_observation(selection)
            require(observed.node[1:] == (selection["node_key"], bound["dns"]), "native_state_changed")
            plan.update(target=target, no_op=True, native_identity=digest([observed.daemon, observed.node]),
                        disclosure="Workspace publication is already absent.")
        else:
            plan.update(target=target, disclosure="Stop this exact foreground workspace publication.")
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
                verified = _absence_observation(selection)
                require(digest([verified.daemon, verified.node]) == original["proposal"]["native_identity"], "native_state_changed")
                retire_orphaned_publication_pin(publication_preflight, _owner_sock(selection), verified,
                    lambda: binding(selection, api) == proposal["binding"],
                    lambda: _worker_gone(unit_state(unit_name(target["request_id"]))),
                    target["request_id"], original["publication"]["inode"])
                return
            stop_id = original.get("publication_stop")
            if stop_id:
                # The original signal is durable. A later approved observer may
                # verify its outcome only once that exact stopper is terminal.
                previous = load(stop_id)
                require(previous["state"] in TERMINAL and previous["selection"] == selection
                        and previous["proposal"]["kind"] == "workspace-entry-unpublish"
                        and previous["proposal"]["target"] == target
                        and _worker_gone(unit_state(unit_name(stop_id))), "publisher_changed")
            else:
                stop_id = record["request_id"]
                original["publication_stop"] = stop_id
                save(original)
        finally:
            os.close(lock)
        # The receipt-bound worker closes its own watch. Never select a PID to kill.
        for _ in range(24):
            original = load(target["request_id"])
            if original["state"] in ("completed", "failed_partial") and original.get("publication_stop") == stop_id:
                require_unpublished()
                obs = _absence_observation(selection)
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

def _same_dispatcher(record, unit):
    return (record["state"] == "running" and record["dispatch"]["boot_id"] == boot_id()
            and unit.get("ActiveState") == "active" and unit.get("SubState") == "running"
            and re.fullmatch(r"[0-9a-f]{32}", record.get("invocation_id", "")) is not None
            and unit.get("InvocationID") == record["invocation_id"]
            and re.fullmatch(r"[1-9][0-9]*", unit.get("MainPID", "")) is not None)


def observe_publication(record, api):
    kind = record["proposal"]["kind"]
    result = {"receipt_state": record["state"], "never_replay": record["state"] != "planned",
              "state": record["state"] if record["state"] in TERMINAL else "unknown",
              "publication_state": "unknown"}
    try:
        if record["state"] == "planned":
            result.update(state="planned", publication_state="pending")
            return result
        if kind == "workspace-entry-unpublish" and record["proposal"].get("no_op"):
            if record["state"] == "completed":
                bound = binding(record["selection"], api)
                if publication_plan(kind, record["selection"], bound) == record["proposal"]:
                    result["publication_state"] = "absent"
            return result
        worker = unit_state(unit_name(record["request_id"]))
        if _same_dispatcher(record, worker):
            result["state"] = "running"
        source = record
        if kind == "workspace-entry-unpublish":
            target = record["proposal"]["target"]
            source = load(target["request_id"])
            require(source["selection"] == record["selection"] and source.get("invocation_id") == target["invocation_id"]
                    and source["proposal"]["kind"] == "workspace-entry-publish", "publisher_changed")
            worker = unit_state(unit_name(source["request_id"]))
        selection, plan = source["selection"], source["proposal"]
        require(binding(selection, api) == plan["binding"], "native_state_changed")
        if _worker_gone(worker):
            if (source["state"] not in TERMINAL and not source.get("invocation_id")
                    and source["dispatch"]["boot_id"] == boot_id()):
                return result
            require_unpublished()
            observed = _absence_observation(selection)
            require(digest([observed.daemon, observed.node]) == plan["native_identity"], "native_state_changed")
            result["publication_state"] = "absent"
            return result
        if not _same_dispatcher(source, worker) or source.get("publication_stop"):
            return result
        marker = source.get("publication", {})
        if marker.get("state") != "published":
            result["publication_state"] = "pending"
            return result
        now = time.time()
        if not source["dispatch"]["submitted_at"] <= now < source["dispatch"]["submitted_at"] + plan["max_seconds"]:
            return result
        end = time.monotonic() + 4
        status_daemon, _, status = publication_preflight._get("status?peers=false", end)
        node = publication_preflight._node(status)
        daemon, _, live = publication_preflight._get("serve-config", end)
        require(status_daemon == daemon and digest([daemon, node]) == plan["native_identity"], "native_state_changed")
        pin = _receipt_pin(source["request_id"])
        session = marker["session"]
        authority = node[2] + ":8443"
        require(live["Foreground"][session] == _public_mapping(authority, pin), "native_state_changed")
        remainder = deepcopy(live)
        del remainder["Foreground"][session]
        publication_preflight._routes(remainder, node[2], _owner_sock(selection), relay_uid=selection["uid"])
        inode = pin.lstat()
        require(stat.S_ISSOCK(inode.st_mode) and [inode.st_dev, inode.st_ino] == marker["inode"]
                and os.path.samestat(inode, _TRIAL_ENTRY.lstat()), "entry_listener_changed")
        generation = _entry_generation(unit_state)
        require(list(generation) == plan["entry_generation"], "entry_unit_changed")
        _check_listener(pin, selection["uid"], generation[1], authority)
        profile_daemon, _, profile = publication_preflight._get("profiles/current", end)
        require(profile_daemon == daemon and digest(profile) == plan["binding"]["profile_digest"]
                and _same_dispatcher(source, unit_state(unit_name(source["request_id"]))), "publisher_changed")
        result["publication_state"] = "published"
    except Exception:
        pass  # Status is read-only. An incomplete native observation remains unknown.
    return result
