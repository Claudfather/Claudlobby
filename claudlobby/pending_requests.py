"""Account-private pointers to recover operator sends after terminal loss.

These immutable records contain no payload or delivery evidence. The destination
retains the request itself. Readers never contact it and never submit a message.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import tempfile
from uuid import UUID

from .command_result import CommandFailure, CommandOutput
from .host_directory import hosts_path, validate_host_label
from .operation_context import _valid_human_alias, is_generated_caller
from .plane.ids import ID_PATTERNS


@dataclass(frozen=True)
class Pending:
    host: str
    binding: str
    host_uid: str
    operator: str
    fleet: str
    recipient: str
    request_id: str
    created_at: str
    launcher: str | None = None

    def __post_init__(self):
        if (not all(isinstance(v, str) and v and v.isprintable() for name, v in asdict(self).items()
                    if name != "launcher" or v is not None)
                or self.launcher is not None and (self.host != "local" or not Path(self.launcher).is_absolute())
                or not re.fullmatch(ID_PATTERNS["host"], self.host_uid)
                or not _valid_human_alias(self.operator)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", self.fleet)
                or not re.fullmatch(r"bot:[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", self.recipient)
                or self.request_id != str(UUID(self.request_id))
                or not datetime.fromisoformat(self.created_at).tzinfo):
            raise ValueError("invalid pending request")
        if self.host != "local":
            validate_host_label(self.host)

    @property
    def ref(self) -> str:
        scope = json.dumps([self.host, self.binding, self.fleet]).encode()
        return f"{hashlib.sha256(scope).hexdigest()}.{self.request_id}"

    @property
    def command(self) -> str:
        return shlex.join([self.launcher or "claudlobby", "--host", self.host, "--fleet", self.fleet,
                           "request", "show", self.request_id])

    def describe(self) -> str:
        return (f"{self.created_at}  {self.host} ({self.host_uid})  {self.fleet}  "
                f"{self.operator} → {self.recipient}  {self.ref}")


def _store():
    return hosts_path().parent / "pending"


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError
        raw = stream.read()
    item = Pending(**json.loads(raw))
    if path.name != item.ref + ".json" or path.parent.name != item.host:
        raise ValueError
    return item


def _create(directory, item):
    # Publish a complete file without ever replacing a prior UUID. A crash
    # before the link leaves only an ignored temporary file.
    fd, temporary = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(asdict(item), stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, directory / (item.ref + ".json"))
        _sync(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _locked(host, *, create=False):
    """One lock per destination. A read of a missing store creates nothing."""
    if host != "local":
        validate_host_label(host)
    directory = _store() / host
    try:
        if create:
            # A brand-new account can have no config directory yet. Persist
            # each new parent link as well as the pointer file itself.
            for path in (directory.parent.parent.parent, directory.parent.parent):
                if not path.is_dir():
                    path.mkdir(mode=0o700, exist_ok=True)
                    _sync(path.parent)
        for path in (directory.parent, directory):
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
                _sync(path.parent)
            try:
                info = path.lstat()
            except FileNotFoundError:
                if create:
                    raise
                yield directory, []
                return
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield directory, [_read(path) for path in directory.iterdir() if path.suffix == ".json"]
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise CommandFailure("unavailable", "private pending request storage is unavailable") from exc


def _check_recipient(items, host_uid, recipient):
    # The canonical recipient already includes its own fleet. A second
    # selection of the same local peer through another fleet must still stop.
    for item in items:
        if (item.host_uid, item.recipient) == (host_uid, recipient):
            raise CommandFailure("conflict", "another send to this recipient is unresolved",
                                 hint=f"Inspect {item.command} first. For a distinct send supply a new --request-id.")


def check_implicit(host_uid, recipient):
    """Give the recovery instruction before the confirmation prompt."""
    _check_recipient(_all(), host_uid, recipient)


@contextmanager
def _destination_lock(candidate):
    # Two aliases or a local launcher can address the very same host. Lock
    # the stable identity first, then take individual alias locks one at a time.
    with _locked(candidate.host, create=True):
        pass
    path = _store() / ("." + candidate.host_uid + ".lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def check_rebind(host, binding):
    """Called inside the host directory lock, before publishing a reviewed route."""
    with _locked(host) as (_, items):
        if any(item.binding != binding for item in items):
            raise CommandFailure("conflict", "this alias has pending sends to another destination",
                                 hint="restore its original binding or inspect claudlobby request pending")


@contextmanager
def _route_lock(host, binding):
    if host == "local":
        yield
        return
    from .remote_operator import bound_host

    # Same lock order as host add. Release both locks before any SSH work.
    fd = os.open(hosts_path().parent / ".hosts.lock", os.O_RDWR | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        if bound_host(host).fingerprint != binding:
            raise CommandFailure("conflict", "the host binding changed before submission")
        yield
    finally:
        os.close(fd)


def reserve(*, host, binding, host_uid, operator, fleet, recipient, request_id, implicit, launcher=None) -> tuple[Pending, bool]:
    """Return the durable pointer and whether the destination must already have a receipt."""
    try:
        candidate = Pending(host, binding, host_uid, operator, fleet, recipient, request_id,
                            datetime.now(timezone.utc).isoformat(), launcher)
        with _route_lock(host, binding), _destination_lock(candidate):
            items = _all()
            if implicit:
                _check_recipient(items, host_uid, recipient)
            for item in items:
                if item.host == host and host != "local" and item.binding != binding:
                    raise CommandFailure("conflict", "restore the original binding for pending requests")
                if (item.host_uid, item.fleet, item.request_id) == (host_uid, fleet, request_id):
                    if (item.ref != candidate.ref or item.operator != operator
                            or item.recipient != recipient or item.launcher != launcher):
                        raise CommandFailure("conflict", "request ID already belongs to another destination",
                                             hint=item.command)
                    # A previous writer may have died just after publication.
                    _sync(_store() / host)
                    return item, True
            with _locked(host, create=True) as (directory, current):
                # Two installations may reuse a launcher path while their
                # identity locks differ. Check again under the local lock.
                if launcher is not None:
                    _check_launcher(current, launcher, host_uid, fleet, request_id)
                _create(directory, candidate)
            return candidate, False
    except ValueError as exc:
        raise CommandFailure("invalid_argument", "invalid pending request scope") from exc
    except OSError as exc:
        raise CommandFailure("unavailable", "unable to lock the approved host directory") from exc


def lookup(host, binding, fleet, request_id) -> Pending | None:
    with _locked(host) as (_, items):
        if host != "local" and any(item.binding != binding for item in items):
            raise CommandFailure("conflict", "restore the original host binding before recovery",
                                 hint="inspect claudlobby request pending")
        return next((item for item in items if (item.binding, item.fleet, item.request_id)
                     == (binding, fleet, request_id)), None)


def _check_launcher(items, launcher, host_uid, fleet, request_id):
    if any((p.launcher, p.fleet, p.request_id) == (str(launcher), fleet, request_id)
           and p.host_uid != host_uid for p in items):
        raise CommandFailure("conflict", "the original local installation identity changed")


def check_local_identity(launcher, host_uid, fleet, request_id):
    """A launcher may have been reused for a different installation."""
    with _locked("local") as (_, items):
        _check_launcher(items, launcher, host_uid, fleet, request_id)


def complete(pointer: Pending) -> bool:
    """Remove only the original pointer after the caller flushed terminal evidence."""
    with _locked(pointer.host) as (directory, items):
        if pointer not in items:
            return False
        (directory / (pointer.ref + ".json")).unlink()
        _sync(directory)
        return True


def _all():
    store = _store()
    try:
        if not stat.S_ISDIR(store.lstat().st_mode):
            raise CommandFailure("unavailable", "invalid pending request directory")
        names = [path.name for path in store.iterdir() if not path.name.startswith(".")]
    except FileNotFoundError:
        return []
    result = []
    for host in names:
        with _locked(host) as (_, items):
            result.extend(items)
    return sorted(result, key=lambda item: item.created_at)


def _row(item, bindings):
    from .remote_operator import bound_host

    if item.host != "local" and item.host not in bindings:
        try:
            bindings[item.host] = bound_host(item.host).fingerprint
        except (CommandFailure, OSError):
            bindings[item.host] = None
    available = item.host == "local" or bindings[item.host] == item.binding
    return {**asdict(item), "ref": item.ref,
            "command": item.command if available else None,
            "hint": None if available else f"Restore the original SSH route and rerun claudlobby host add {item.host}."}


def dispatch(args):
    from .remote_operator import confirm

    if is_generated_caller() or args.seed or args.fleet is not None:
        raise CommandFailure("invalid_argument", "request pending requires an unscoped local operator")
    items = _all()
    if args.dismiss is not None:
        matches = [item for item in items if item.ref == args.dismiss]
        if len(matches) != 1:
            raise CommandFailure("conflict" if matches else "not_found", "use one complete pending reference")
        item = matches[0]
        if not confirm(f"{item.describe()}\nDismiss this local reference? The delivery outcome remains unknown."):
            raise CommandFailure("conflict", "dismissal requires explicit confirmation in a terminal")
        if not complete(item):
            raise CommandFailure("conflict", "the pending reference changed during confirmation")
        return CommandOutput({"dismissed": item.ref, "outcome": "unknown"},
                             lines=(f"Dismissed {item.ref} locally. Delivery outcome remains unknown.",))
    bindings = {}
    rows = [_row(item, bindings) for item in items]
    lines = [f"{item.describe()}\n  {row['command'] or row['hint']}" for item, row in zip(items, rows)]
    return CommandOutput({"items": rows}, lines=tuple(lines) or ("No pending sends.",))
