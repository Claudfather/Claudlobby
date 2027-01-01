"""The stop door's local record of a deliberate stop (#2243).

`bot stop` removes the bot's unit file, and that missing file is the framework's
fact that a bot is stopped: activation refuses to start such a bot, keepalive
skips it, reconcile reads it as not enrolled, and fleet-pulse reads it with
`svc_is_registered`. The unit file says THAT a bot is stopped; this record says
the stop was MEANT. The stop door writes it on every stop, before the unit file
goes and whatever the plane does, and `bot start` removes it once the unit is
back. fleet-pulse reads only this record to keep a stopped bot silent, so a stop
made while the plane is down stays quiet; the plane's `bot_stopped` row is the
audit trail. A bot with no unit file and no record is a fault (`unit_missing`).
A record that outlives its stop would keep a later loss of the unit silent, so
fleet-pulse removes one it finds beside an installed unit once it is older than
any stop takes (a unit back through another door, or a start or stop that
failed partway), and a start that cannot remove it says so (`stop_record_kept`).

One JSON line in `<bot_dir>/data/.stopped`, keys sorted. fleet-pulse.sh reads
`stopped_epoch` and `by` from it with sed, so `by` is held to a plain alias and
the line never breaks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import re
import stat
import tempfile
import time

from .stdio_json import unique_object

RECORD_NAME = ".stopped"
_BY = re.compile(r"[A-Za-z0-9:/._@-]{1,128}")
_REASON_MAX_BYTES = 2000


class StopRecordError(ValueError):
    pass


def record_path(bot_dir: Path) -> Path:
    return Path(bot_dir) / "data" / RECORD_NAME


def _data_dir(bot_dir: Path, *, create: bool) -> Path:
    data = Path(bot_dir) / "data"
    try:
        info = data.lstat()
    except FileNotFoundError:
        if not create:
            raise
        data.mkdir(mode=0o700)
        info = data.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise StopRecordError("the bot's data directory is not a directory this user owns")
    return data


def check_reason(reason: str | None) -> str | None:
    """A stop reason is one printable line of at most 2000 UTF-8 bytes, or none."""
    if reason is None:
        return None
    if (not isinstance(reason, str) or not reason.strip() or not reason.isprintable()
            or len(reason.encode("utf-8")) > _REASON_MAX_BYTES):
        raise StopRecordError("a stop reason is one printable line of at most 2000 UTF-8 bytes")
    return reason


def _strict_stop(bot: Path) -> tuple[str, dict | None, os.stat_result | None]:
    """``absent``, ``recorded`` with what the record holds, or ``unknown`` for one that is
    not exactly what the stop door writes."""
    from .supervision_inventory import read_bounded_regular

    path = record_path(bot)
    try:
        if path.resolve() != path:
            return "unknown", None, None
        info, raw = read_bounded_regular(path, 16384)
        if info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022:
            return "unknown", None, None
        stop = json.loads(raw, object_pairs_hook=unique_object)
        if (not isinstance(stop, dict)
                or set(stop) != {"by", "request_id", "stopped_epoch", "stopped_at", "reason"}
                or not isinstance(stop["by"], str) or not _BY.fullmatch(stop["by"])
                or not isinstance(stop["request_id"], str) or not stop["request_id"]
                or type(stop["stopped_epoch"]) is not int or stop["stopped_epoch"] < 0
                or stop["stopped_at"] != time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stop["stopped_epoch"]))):
            return "unknown", None, None
        check_reason(stop["reason"])
    except FileNotFoundError:
        return "absent", None, None
    except (ValueError, OSError, RuntimeError, OverflowError):
        return "unknown", None, None
    return "recorded", stop, info


def stop_evidence(bot: Path) -> tuple[str, tuple[int, int] | None]:
    """Strict forecast evidence. Leave the pulse's lenient presence check unchanged."""
    state, _, info = _strict_stop(bot)
    return state, None if info is None else (info.st_ino, info.st_ctime_ns)


def deliberate_stop(bot_dir: Path, label: str) -> dict | None:
    """What a read may say of a bot whose session is down: None when nothing says it was
    stopped on purpose (there is no record, or its unit is installed: a stop only half done,
    or a bot started since), else ``state`` ``recorded`` with ``since`` and ``by``, or
    ``unknown`` when the record cannot be trusted or nobody can tell whether the unit is
    installed. An empty ``label`` is a unit nobody can name."""
    state, stop, _ = _strict_stop(Path(bot_dir).resolve())
    if state == "absent":
        return None
    try:
        if label and unit_installed(label):
            return None
    except OSError:
        label = ""
    if not label or stop is None:
        return {"state": "unknown", "since": None, "by": None}
    return {"state": state, "since": stop["stopped_at"], "by": stop["by"]}


def write_stop(bot_dir: Path, *, by: str, reason: str | None, request_id: str,
               now: float | None = None) -> dict:
    """Write (or replace) the record, atomically, and return what it holds."""
    if not isinstance(by, str) or not _BY.fullmatch(by):
        raise StopRecordError("the recorded caller must be a plain alias")
    reason = check_reason(reason)
    epoch = int(time.time() if now is None else now)
    record = {"by": by, "reason": reason, "request_id": str(request_id),
              "stopped_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch)),
              "stopped_epoch": epoch}
    write_line(bot_dir, RECORD_NAME, record)
    return record


def write_line(bot_dir: Path, name: str, record: dict) -> None:
    """Replace ``<bot_dir>/data/<name>`` with one sorted JSON line, atomically."""
    replace_json(_data_dir(bot_dir, create=True), name, record)


def replace_json(directory: Path, name: str, record: dict) -> None:
    """Replace ``directory/name`` with one sorted JSON line, atomically and fsynced."""
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="." + name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, Path(directory) / name)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_line(path: Path) -> dict | None:
    """None when there is no file; {} when one is there but cannot be read."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    if not stat.S_ISREG(info.st_mode):
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # RecursionError: nested past Python's limit
        return {}
    return value if isinstance(value, dict) else {}


def read_stop(bot_dir: Path) -> dict | None:
    """None when there is no record; {} when one is there but cannot be read.

    Presence is the fact the sweep keeps a bot silent on, so an unreadable
    record still says a stop was recorded."""
    return read_line(record_path(bot_dir))


def clear_stop(bot_dir: Path) -> bool:
    """Remove the record; True when there was one."""
    try:
        record_path(bot_dir).unlink()
    except FileNotFoundError:
        return False
    return True


def clear_same_stop(bot_dir: Path, record: dict | None) -> bool:
    """Remove the record only while it is still ``record``, as read_stop gave it. For a caller that holds the lock
    every stop is written under, so that no other can come between the look and the removal."""
    return record is not None and read_stop(bot_dir) == record and clear_stop(bot_dir)


def unit_installed(label: str, *, home: Path | None = None, system: str | None = None) -> bool:
    """Whether the bot's unit file is installed: supervisor.sh's `svc_is_registered`,
    for Python readers (parity-pinned by tests/test_stop_record.py). Raises OSError when nobody
    can tell, on every Python: ``Path.is_file`` answers False for that from 3.14."""
    if not label:
        return False
    home = Path.home() if home is None else Path(home)
    system = platform.system() if system is None else system
    if system == "Linux":
        unit = home / ".config/systemd/user" / f"{label}.service"
    elif system == "Darwin":
        unit = home / "Library/LaunchAgents" / f"{label}.plist"
    else:
        return False
    try:
        return stat.S_ISREG(unit.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
