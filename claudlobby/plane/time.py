"""Read-side ordering of stored ISO instants; never rewrite the ledger.

Aware timestamps sort by a fixed-width UTC key at Python datetime's full
microsecond precision. Malformed, naive, or UTC-overflowing historical values
return NULL in SQL and are excluded by chronology queries, never promoted to
current state. Stored source timestamps remain the presentation values.
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import re
import sqlite3


def instant_key(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if at.tzinfo is None:
            return None
        return at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


#: What `--since` on a list takes, said without the value that was typed (#4230).
SINCE_FORMS = ("--since needs a time with its zone, such as 2026-12-23T00:00:00+01:00, or a number of minutes, "
               "hours or days such as 30m, 24h or 7d")
_BACK = re.compile(r"([1-9][0-9]{0,5})([mhd])")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def moment_back(value: object) -> datetime | None:
    """The moment that ``30m``, ``24h`` or ``7d`` names, counted back from now; None for anything else."""
    found = _BACK.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        return None
    try:
        return datetime.now(timezone.utc) - timedelta(**{_UNITS[found[2]]: int(found[1])})
    except OverflowError:
        return None


def register_instant_key(conn: sqlite3.Connection) -> None:
    """Register our reserved function once, including on caller-owned DBs.

    Replacing a function while a cursor is active fails in sqlite3, so probe
    its presence before registering. This also leaves row_factory untouched.
    """
    try:
        conn.execute("SELECT claudlobby_instant_key(NULL)").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such function: claudlobby_instant_key" not in str(exc):
            raise
        conn.create_function("claudlobby_instant_key", 1, instant_key, deterministic=True)


def first_ledger_row(conn: sqlite3.Connection, reached: Callable[[str], bool], before: int | None = None) -> int:
    """The first ingest_seq whose `ingested_at` is `reached`, or the one after the last row.
    With *before*, the number of a row that is reached, only the rows up to that one are searched.

    The ledger has no index by time, but its times grow with its key, so halving
    finds the row in a few dozen reads, however long the record is.
    """
    low, high = 1, before or conn.execute(
        "SELECT COALESCE(MAX(ingest_seq), 0) + 1 FROM ingest_ledger").fetchone()[0]
    while low < high:
        middle = (low + high) // 2
        seq, written = conn.execute("SELECT ingest_seq, ingested_at FROM ingest_ledger WHERE ingest_seq >= ?"
                                    " ORDER BY ingest_seq LIMIT 1", (middle,)).fetchone()
        if reached(written):
            high = middle
        else:
            low = seq + 1
    return low


#: How far a clock may have been behind when it stamped a row that is still found by its moment.
CLOCK_SPARE = timedelta(days=1)


def first_row_since(conn: sqlite3.Connection, moment: datetime) -> int:
    """The first ingest_seq that can hold something that happened at *moment* or later.

    Nothing is recorded before it happens, so what was recorded earlier need not
    be read. Something recorded late has a late number, however old it is.

    A computer without a clock of its own starts with an old time until the
    network corrects it, and leaves rows with old times between newer ones. The
    halving may end behind them. So the rows 1, 2, 4, 8 ... before the place found
    are looked at too, and when one of them is young enough, the search goes on
    before it. Two kinds of rows stay hidden: rows behind more wrong times than
    lie between them and the day before *moment* (about a day on a clock more than
    a day behind, or several such jumps), and rows recorded with a wrong time
    themselves, after a day in which nothing was recorded.
    """
    try:
        since = (moment - CLOCK_SPARE).astimezone(timezone.utc).isoformat()
    except OverflowError:
        return 1  # the calendar has no day before *moment*

    def reached(written: str) -> bool:
        return written >= since

    place, back = first_ledger_row(conn, reached), 1
    while back < place:
        seq, written = conn.execute("SELECT ingest_seq, ingested_at FROM ingest_ledger WHERE ingest_seq <= ?"
                                    " ORDER BY ingest_seq DESC LIMIT 1", (place - back,)).fetchone() or (0, "")
        if reached(written):
            place, back = first_ledger_row(conn, reached, before=seq), 1
        else:
            back *= 2
    return place
