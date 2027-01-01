"""The local record of a paused fleet (#2065): read, write and the line every view says.

One JSON line, ``<root>/state/fleet-pause/<fleet>.json``, which ``manager-checkin.sh``
reads in bash. A record that is there and cannot be read still means that somebody
paused, so no reader takes it for no pause. ``brief`` imports this module at every
start, so it stays light; ``fleet_pause.py`` has the two operations.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time

from .stop_record import _BY, StopRecordError, check_reason, replace_json

_SINCE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_KEYS = {"by", "reason", "request_id", "since"}
_MAX_BYTES = 16384
_UNREADABLE = {"state": "unreadable"}


class FleetPauseError(ValueError):
    pass


class FleetPauseInputError(FleetPauseError):
    pass


def pause_path(root: Path, fleet: str) -> Path:
    return Path(root) / "state" / "fleet-pause" / f"{fleet}.json"


def _check_reason(reason: str) -> None:
    try:
        if check_reason(reason) is not None:
            return
    except StopRecordError:
        pass
    raise FleetPauseInputError("--reason must be one printable line of at most 2000 UTF-8 bytes")


def read_pause(root: Path, fleet: str) -> dict | None:
    """None, ``paused`` with since, by and reason, or ``unreadable`` for anything there
    that is not exactly the record."""
    path = pause_path(root, fleet)
    try:
        path.lstat()  # with no record, nothing more is loaded
        from .supervision_inventory import read_bounded_regular

        _, raw = read_bounded_regular(path, _MAX_BYTES)
        record = json.loads(raw)
        if not (isinstance(record, dict) and set(record) == _KEYS
                and all(isinstance(value, str) and value for value in record.values())
                # A person who corrects the record by hand types a letter, not its escape.
                and any(raw == (json.dumps(record, sort_keys=True, ensure_ascii=escaped)
                                + "\n").encode() for escaped in (True, False))
                and _BY.fullmatch(record["by"]) and _SINCE.fullmatch(record["since"])):
            return dict(_UNREADABLE)
        _check_reason(record["reason"])
    except FileNotFoundError:
        # A folder that links to nothing is something there, not an absence.
        if path.parent.is_symlink() and not path.parent.exists():
            return dict(_UNREADABLE)
        return None
    except (OSError, RuntimeError, ValueError):  # RuntimeError: nested past Python's limit
        return dict(_UNREADABLE)
    return {"state": "paused", "since": record["since"], "by": record["by"],
            "reason": record["reason"]}


def pause_line(pause: dict, *, limit: int | None = None) -> str:
    """What every view says of a pause; ``limit`` clips the reason."""
    if pause["state"] == "unreadable":
        return ("Paused: the pause record cannot be read. The check-in beat holds, but for one "
                "check-in every six hours by default; `fleet resume` removes the record.")
    reason = pause["reason"]
    if limit:
        from .task_recheck import _clip

        reason = _clip(reason, limit)
    return f"Paused since {pause['since']}, by {pause['by']}, because {reason}"


def brief_pause_line(pause: dict, *, limit: int | None = None) -> str:
    """``pause_line`` for the reader of a brief, who is about to work: it ends with what to do."""
    return pause_line(pause, limit=limit) + (
        " Start no new work." if pause["state"] == "unreadable" else "; start no new work")


def write_pause(root: Path, fleet: str, *, by: str, reason: str, request_id: str,
                now: float | None = None) -> dict:
    """Write (or replace) the record, atomically, and return what it holds. Nobody is
    checked and no event is sent: ``fleet_pause.pause_fleet`` does both."""
    if not isinstance(by, str) or not _BY.fullmatch(by):
        raise FleetPauseError("the recorded caller must be a plain alias")
    _check_reason(reason)
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))
    record = {"by": by, "reason": reason, "request_id": str(request_id), "since": since}
    path = pause_path(root, fleet)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace_json(path.parent, path.name, record)
    return record
