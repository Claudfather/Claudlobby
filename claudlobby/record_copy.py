"""The copy of the record that is saved before its backlog of old rows goes.

The nightly clean-up (`commands/plane_maintenance.py`) deletes old `tool_call` and `wip_uncommitted` rows. Until it
has been through the backlog once, it does so only while a checked copy of the whole record lies beside it. The copy
belongs to a person: only its owner can read it, and once it is noted nothing here deletes or overwrites it.
`claudlobby plane doctor` names every one that lies there.

A note beside the copy says which file it is and how far it reaches. Without a note that fits, there is no copy.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import time

from . import migration_apply
from .plane.db import connect_ro, db_file
from .plane.retention import first_pass_complete, old_system_rows
from .plane.wal import wal_size
from .stop_record import read_line, replace_json

NOTE = "old-rows-copy.json"
_NAME = "plane-before-old-rows"

#: `disk-monitor.sh` raises its alert above this share of the disk.
_DISK_SHARE = 0.90
#: SQLite writes a copy under a name of its own first. One this old belongs to nobody any more.
_LEFTOVER_S = 3600


class OldRowsStay(Exception):
    """No old row may go now. The text says why."""


def _folder(root: Path) -> Path:
    return db_file(root).parent


@contextmanager
def alone(root: Path) -> Iterator[None]:
    """One clean-up at a time: two would save two copies, and neither would count the other's on the disk."""
    fd = os.open(_folder(root) / "old-rows.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OldRowsStay("another clean-up is at work") from None
        yield
    finally:
        os.close(fd)


def _file(path: Path) -> list[int] | None:
    """What tells this file from any other that may take its place. None when it is not a regular file."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns, info.st_ino] if stat.S_ISREG(info.st_mode) else None


def is_there(root: Path, note: dict) -> bool:
    """Whether the copy that this note names still lies there, as the file that was noted."""
    name, file = note.get("name"), note.get("file")
    return isinstance(name, str) and file is not None and _file(_folder(root) / name) == file


def current(root: Path, conn: sqlite3.Connection) -> dict | None:
    """The note, while its copy is there and was taken from this record."""
    note = read_line(_folder(root) / NOTE) or {}
    if type(note.get("last_row")) is not int or type(note.get("days")) is not int or not is_there(root, note):
        return None
    row = conn.execute("SELECT event_id FROM ingest_ledger WHERE ingest_seq = ?", (note["last_row"],)).fetchone()
    return note if row and row[0] == note.get("last_event") else None


def save(root: Path, *, now: datetime, days: int) -> dict:
    """Save a copy of the whole record, check it, count its old rows and note which file it is."""
    folder, path = _folder(root), None
    try:
        _clear(folder)
        size = db_file(root).stat().st_size + wal_size(root)
        disk = shutil.disk_usage(folder)
        if disk.used + size >= _DISK_SHARE * (disk.used + disk.free):
            raise OldRowsStay(f"there is no room for {_megabytes(size)}: the disk must stay under"
                              f" {_DISK_SHARE:.0%} full with them")
        path = folder / f"{_NAME}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S.%fZ}.db"
        replace_json(folder, NOTE, {"making": path.name})
        with closing(connect_ro(db_file(root))) as record:
            migration_apply._backup(record, path)
        with closing(connect_ro(path)) as copy:
            last_row, last_event = copy.execute(
                "SELECT ingest_seq, event_id FROM ingest_ledger ORDER BY ingest_seq DESC LIMIT 1").fetchone()
            old_rows = old_system_rows(copy, now=now, days=days)
        note = {"name": path.name, "file": _file(path), "days": days, "old_rows": old_rows,
                "last_row": last_row, "last_event": last_event}
        replace_json(folder, NOTE, note)
        return note
    except (OSError, sqlite3.Error, migration_apply.MigrationApplyError, OldRowsStay) as exc:
        with suppress(OSError):
            if path:
                path.unlink(missing_ok=True)
            replace_json(folder, NOTE, {"problem": str(exc)})
        raise OldRowsStay(f"no copy of the record could be saved: {exc}") from exc


def _clear(folder: Path) -> None:
    """Remove what is left of a night that was cut while it made a copy. No row has gone by a copy without a note."""
    making = (read_line(folder / NOTE) or {}).get("making")
    for path in folder.glob(f"{_NAME}-*.db"):
        if path.name == making:
            path.unlink()
    for path in folder.glob(".plane-backup-*"):
        if time.time() - path.lstat().st_mtime > _LEFTOVER_S:
            path.unlink()


def about(path: Path) -> dict:
    """Place, size and date of a copy."""
    info = path.lstat()
    return {"path": str(path), "size": info.st_size,
            "saved_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds")}


def in_words(path: Path) -> str:
    copy = about(path)
    return f"{copy['path']} ({_megabytes(copy['size'])}, saved {copy['saved_at']})"


def _megabytes(size: int) -> str:
    return f"{size / 1e6:.0f} MB"


def told(root: Path, conn: sqlite3.Connection) -> Iterator[tuple[bool, str, str]]:
    """What the doctor says: every copy that lies there, and why old rows stay when none could be saved."""
    done = first_pass_complete(conn)
    needed = None if done else current(root, conn)
    for path in sorted(_folder(root).glob(f"{_NAME}-*.db")):
        yield True, "copy of the record", f"{in_words(path)}: " + (
            "keep it: old events are deleted only while it is there" if needed and path.name == needed["name"]
            else "it can go when nobody needs the events in it that were deleted since")
    problem = (read_line(_folder(root) / NOTE) or {}).get("problem")
    if problem and not done:
        yield False, "old rows", f"none is deleted, because no copy of the record could be saved: {problem}"
