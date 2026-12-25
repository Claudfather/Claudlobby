"""Pausing a fleet: the check-in beat starts no new work until somebody resumes (#2065).

The two operations; the record itself is ``pause_record.py``. The Plane's
``fleet_paused`` and ``fleet_resumed`` events are the audit trail, and neither a pause
nor a resume waits for them. No bot is stopped. As with a stop, a person's word outranks a
bot's: a person's pause takes over a manager's, and a manager cannot end a person's.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import os
from pathlib import Path
import stat
from uuid import uuid4

from .context import resolve_paths
from .operation_context import is_generated_caller, resolve_operation_scope
from .pause_record import (_UNREADABLE, FleetPauseError, _check_reason, pause_path, read_pause,
                           write_pause)
from .plane.emit_api import emit_batch
from .plane.fleet_events import fleet_event_request
from .runtime_admission import (RuntimeIdentity, bound_runtime_release, mutation_admission,
                                runtime_provenance, runtime_release_id)
from .stop_request import _is_bot


@contextmanager
def _locked(path: Path):
    """The record's folder, made and locked, and synced after a change. Yields True when
    the folder was closed, so that nobody could read the record until it was opened here."""
    folder = path.parent
    refused = FleetPauseError("only this account may own and change the folder state/fleet-pause; "
                              "make it a folder of yours, run chmod 700 on it, then try again")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        before = folder.lstat()
        if (stat.S_ISDIR(before.st_mode) and before.st_uid == os.getuid()
                and not before.st_mode & 0o022):
            os.chmod(folder, 0o700)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise refused from exc
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise refused
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield not before.st_mode & stat.S_IXUSR
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove(path: Path) -> None:
    """Take away whatever stands where the record belongs; a folder only when it is empty."""
    try:
        if stat.S_ISDIR(path.lstat().st_mode):
            path.rmdir()
        else:
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise FleetPauseError(f"state/fleet-pause/{path.name} cannot be removed; "
                              "move it away by hand, then try again") from exc


@contextmanager
def _admitted(root: Path | None, fleet: str | None, identity: RuntimeIdentity | None):
    """The data root, the fleet, who asks and the admitted runtime, for a person or the
    selected fleet's manager. A timer has no bot origin and is no person."""
    selected_root = resolve_paths(root=root).root
    with mutation_admission(selected_root, identity=identity or RuntimeIdentity.current(),
                            expected_release=os.environ.get("CLAUDLOBBY_RELEASE_ID")) as release:
        selected, origin = resolve_operation_scope(root=selected_root, fleet=fleet)
        if (is_generated_caller() if origin is None else
                (origin.fleet.name != selected.fleet.name or origin.bot_id != selected.fleet.manager)):
            raise FleetPauseError("only a person at this computer or this fleet's manager "
                                  "may pause or resume it")
        bound_runtime_release(selected.paths.package, generated=origin is not None)
        by = "operator" if origin is None else f"bot:{origin.fleet.name}/{origin.bot_id}"
        yield selected.paths.root, selected.fleet.name, by, release


@dataclass(frozen=True)
class FleetPauseResult:
    fleet: str
    changed: bool
    pause: dict | None  # as read_pause gives it: what stands, or what a resume removed
    recording: str
    release_id: str | None
    source_revision: str | None = None
    config_fingerprint: str | None = None

    def data(self) -> dict:
        result = asdict(self)
        if self.source_revision is None:
            result.pop("source_revision")
            result.pop("config_fingerprint")
        return result


def _recorded(emit, root: Path, row: dict) -> str:
    """Send the event. No ``require_commit``: with the Plane down it waits in the spool."""
    try:
        status = emit(root, [row])[0].status
    except Exception:  # the pause stands without the shared record
        return "degraded"
    return {"committed": "committed", "duplicate": "committed",
            "spooled": "queued"}.get(status, "degraded")


def pause_fleet(*, root: Path | None, fleet: str | None, reason: str,
                identity: RuntimeIdentity | None = None, emit=emit_batch) -> FleetPauseResult:
    _check_reason(reason)
    with _admitted(root, fleet, identity) as (data_root, name, by, release):
        path = pause_path(data_root, name)
        request_id = str(uuid4())
        with _locked(path) as was_closed:
            standing = dict(_UNREADABLE) if was_closed else read_pause(data_root, name)
            changed = (standing is None or standing == _UNREADABLE
                       or _is_bot(standing["by"]) and not _is_bot(by))
            if changed:
                if standing and path.is_dir() and not path.is_symlink():
                    _remove(path)
                write_pause(data_root, name, by=by, reason=reason, request_id=request_id)
                standing = read_pause(data_root, name)
        recording = "not_requested"
        if changed:
            recording = _recorded(emit, data_root, fleet_event_request(
                "fleet_paused", fleet=name, subject_kind="fleet", subject=name,
                source="fleet-pause", key=request_id,
                data={"by": by, "reason": reason, "request_id": request_id}))
        return FleetPauseResult(name, changed, standing, recording, runtime_release_id(release),
                                **runtime_provenance(release))


def resume_fleet(*, root: Path | None, fleet: str | None,
                 identity: RuntimeIdentity | None = None, emit=emit_batch) -> FleetPauseResult:
    with _admitted(root, fleet, identity) as (data_root, name, by, release):
        path = pause_path(data_root, name)
        standing = None
        if read_pause(data_root, name) is not None:  # resuming no pause creates nothing
            with _locked(path) as was_closed:
                standing = dict(_UNREADABLE) if was_closed else read_pause(data_root, name)
                # An unreadable record names nobody, so it may be anyone's to remove.
                if standing and _is_bot(by) and not _is_bot(standing.get("by", by)):
                    raise FleetPauseError("a person asked for this pause, so a bot cannot take it back")
                if standing:
                    _remove(path)
        recording = "not_requested"
        if standing:
            request_id = str(uuid4())
            # An unreadable record names nobody, so those three are null.
            recording = _recorded(emit, data_root, fleet_event_request(
                "fleet_resumed", fleet=name, subject_kind="fleet", subject=name,
                source="fleet-pause", key=request_id,
                data={"by": by, "reason": standing.get("reason"), "request_id": request_id,
                      "paused_since": standing.get("since"), "paused_by": standing.get("by")}))
        return FleetPauseResult(name, standing is not None, standing, recording,
                                runtime_release_id(release), **runtime_provenance(release))
