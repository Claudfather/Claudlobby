"""Connection factory + path resolution (design v2 F3).

The db is HOST-scoped: <root>/state/plane/plane.db — outside every vault
working tree so message bodies can never ride a vault sync (spec §5).
"""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from .time import register_instant_key


def db_file(root: Path) -> Path:
    """WHERE the db lives — a pure join, no side effect. Readers and every
    exists-before-connect check use this; ``db_path`` (which creates the
    0700 directory) is for writers only."""
    return Path(root) / "state" / "plane" / "plane.db"


def db_path(root: Path) -> Path:
    p = db_file(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)            # round-2 F8: dirs 0700
    return p


def open_ro(root: Path, *, timeout: float = 5.0) -> tuple[sqlite3.Connection | None, str | None]:
    """The exists-before-connect probe every read door shares: a read-only
    connection, or ``(None, reason)`` when the db is absent or cannot be
    opened — the caller prints or degrades, never guesses. ``db_file`` is a
    pure join, so a refusal leaves no directory behind."""
    path = db_file(root)
    try:
        return connect_ro(path, timeout=timeout), None
    except FileNotFoundError:
        return None, f"no plane db at {path}"
    except (OSError, sqlite3.Error) as exc:
        return None, f"plane db unreadable: {exc}"


def connect_ro(path: Path, *, timeout: float = 5.0) -> sqlite3.Connection:
    """Read-only, and the file must ALREADY exist: ``connect`` auto-creates a
    db, so a read door on a typo'd root would otherwise open an empty plane
    and report everything missing (the J1 exists-before-connect finding).
    Rows are ``sqlite3.Row``; ``query_only`` makes a stray write a SQL error.

    A read here holds a snapshot of the plane for as long as its statement is
    open, and while it does the daemon's checkpoint cannot reset the WAL
    (#1905). A loop over a live cursor keeps the statement open for the whole
    loop, so fetch the rows first and do the per-row work after."""
    # Missing storage requires explicit initialization. An existing directory,
    # device or FIFO is an unavailable database, never an empty host. Refuse
    # before SQLite can block on a special file; emit retains its spool path.
    try:
        path = Path(path).absolute()
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise
    except OSError as exc:
        # A broken parent or denied stat is unavailable storage, not a missing
        # schema. Keep the same operational classification SQLite open uses.
        error = sqlite3.OperationalError("unable to open database file")
        # Python 3.10 lacks the named error constants/attributes. Preserve its
        # existing message-based infrastructure classification in that runtime.
        if hasattr(sqlite3, "SQLITE_CANTOPEN"):
            error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
        error.sqlite_errorname = "SQLITE_CANTOPEN"
        raise error from exc
    if not stat.S_ISREG(mode):
        raise sqlite3.OperationalError("unable to open database file: not a regular file")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    register_instant_key(conn)
    conn.execute("PRAGMA query_only = 1")
    return conn


def connect(path: Path, *, synchronous: str = "NORMAL") -> sqlite3.Connection:
    """Open the plane for writing.

    ``synchronous`` is a parameter rather than a constant because the two
    writers want different answers and for the same underlying reason (#1693).
    A per-batch caller closes its connection, and the last-connection close runs
    a TRUNCATE checkpoint that fsyncs anyway, so NORMAL costs it nothing to keep.
    A LONG-LIVED caller never closes, so nothing else would ever fsync its
    commits -- it passes FULL, which makes the commit itself sync the WAL and
    puts durability on the commit instead of on the close. Measured on this
    estate's SD storage: that is ~2.9x FASTER at the median than today's
    per-batch truncate, so the guarantee got cheaper rather than dearer.
    """
    # sqlite creates 0644 by default (probe-confirmed) — pre-create 0600 and
    # re-tighten the WAL/SHM siblings, which are created at their own time.
    if str(path) != ":memory:" and not Path(path).exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    conn = sqlite3.connect(path, timeout=5.0)
    conn.isolation_level = None           # autocommit — ingest/migrate own txns
    conn.row_factory = sqlite3.Row
    register_instant_key(conn)
    # busy_timeout FIRST, so the WAL switch below waits for a concurrent
    # creator where it can; the fresh-file case SQLite will NOT wait on (a
    # would-be deadlock between two first writers returns BUSY at once) is
    # retried by emit_batch before anything is spooled.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    if synchronous.upper() not in ("NORMAL", "FULL"):
        raise ValueError(f"unsupported synchronous={synchronous!r}")
    conn.execute(f"PRAGMA synchronous = {synchronous.upper()}")
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        for suffix in ("", "-wal", "-shm"):
            f = str(path) + suffix
            if os.path.exists(f):
                os.chmod(f, 0o600)
    return conn
