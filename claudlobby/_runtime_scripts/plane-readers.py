#!/usr/bin/env python3
"""plane-readers.py — the plane answering the LIST readers, stdlib (cutover chunk 5).

The matcher (``dispatch-overdue.py``) is a stdlib script every consumer shells,
so importing its plane source must stay dependency-light. The report capability
alone loads the shared stdlib package report codec lazily (the ``plane-lookup.py`` /
the retired shadow check's precedent — every stdlib door imports THIS module's ``connect``
so the read-only open, its schema probe and its transient retry live once).
This module is the stdlib twin of the package definitions — keep them in step
(the open SQL is pinned byte-identical):

- ``open_rows``     ↔ ``claudlobby.plane.queries.OPEN_ASSIGNMENTS_AT_SQL`` +
                      the plane's own open set (`queries.OPEN_ASSIGNMENTS_AT_SQL`)
- ``past_due_rows`` ↔ the watchdog's overdue rules (deadline
                      passed, the expiry cap, the bot's own ``progress`` inside
                      the grace — the watchdog's rules, mirrored, each row with
                      its verdict; id-less rows are KEPT, as that reader keeps them)

Read-only (``mode=ro`` + ``query_only``). A missing or unopenable db raises
``PlaneUnreachable`` — the caller refuses, it never falls back to the JSONL:
rollback is the flag, not a silent fallback.
"""

from __future__ import annotations

import functools
import os
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class PlaneUnreachable(RuntimeError):
    pass


def _selected_package_module(name: str):
    """Load a stdlib-only sibling module from this native script's own build.

    Shell readers use ``-S -E``: neither site packages nor PYTHONPATH can
    select the package. Source and a built release both keep these scripts
    in ``claudlobby/_runtime_scripts/`` inside the package. No other layout is
    a valid fallback for these readers.
    """
    import importlib
    import sys

    if name not in {"report_payload", "task_queries", "task_questions", "task_state"}:
        raise PlaneUnreachable("unsupported native package reader")
    native = os.path.dirname(os.path.realpath(__file__))
    if (os.path.basename(native) != "_runtime_scripts"
            or os.path.basename(os.path.dirname(native)) != "claudlobby"):
        raise PlaneUnreachable("native reader is outside a selected Claudlobby layout")
    package = os.path.dirname(native)
    package = os.path.realpath(package)
    target = os.path.join(package, f"{name}.py")
    if not os.path.isfile(os.path.join(package, "__init__.py")) or not os.path.isfile(target):
        raise PlaneUnreachable(f"selected Claudlobby package lacks {name}")
    parent = os.path.dirname(package)
    if sys.path[:1] != [parent]:
        sys.path.insert(0, parent)
    try:
        selected = importlib.import_module("claudlobby")
    except ImportError as exc:
        raise PlaneUnreachable(f"selected Claudlobby package cannot load {name}: {exc}") from exc
    if (not isinstance(getattr(selected, "__file__", None), str)
            or os.path.realpath(selected.__file__) != os.path.join(package, "__init__.py")):
        raise PlaneUnreachable(f"{name} came from outside the selected Claudlobby package")
    try:
        module = importlib.import_module(f"claudlobby.{name}")
    except ImportError as exc:
        raise PlaneUnreachable(f"selected Claudlobby package cannot load {name}: {exc}") from exc
    if (not isinstance(getattr(module, "__file__", None), str)
            or os.path.realpath(module.__file__) != target):
        raise PlaneUnreachable(f"{name} came from outside the selected Claudlobby package")
    return module


def db_file(root: str) -> str:
    return os.path.join(root, "state", "plane", "plane.db")


OPEN_RETRY_S = 0.25


def _open(path: str, readonly_uri: bool) -> sqlite3.Connection:
    conn = (sqlite3.connect(f"{Path(path).absolute().as_uri()}?mode=ro", uri=True, timeout=2.0) if readonly_uri
            else sqlite3.connect(path, timeout=2.0))
    conn.execute("PRAGMA query_only = 1")
    conn.execute("SELECT 1 FROM identity_registry LIMIT 0")   # the schema is there
    return conn


def connect(root: str, *, retries: int = 1) -> sqlite3.Connection:
    """A connection that only READS, whose first read has succeeded.

    The `mode=ro` URI open is tried first. On a WAL database whose writer
    has closed (no `-wal`/`-shm` beside it), the SQLite bundled with the
    system python3 the bash doors run answers "unable to open database
    file" for a read-only URI — it cannot create the shared-memory file
    from a read-only handle. That was the Mini's ~20s "transient" after a
    daemon restart, and it is deterministic under /usr/bin/python3 3.9. So
    a CANTOPEN falls back to a normal connection held read-only by
    `PRAGMA query_only` (SQLite may create the WAL side files; the pragma
    refuses every write). Anything else is retried once after a short
    pause, then raised: refuse, never answer empty.

    Each read holds a snapshot for as long as its statement is open, and the
    daemon's checkpoint cannot reset the WAL past it (#1905). So a loop that
    queries or parses per row fetches its rows first."""
    path = db_file(root)
    if not os.path.isfile(path):
        raise PlaneUnreachable(f"no plane db at {path}")
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            return _open(path, readonly_uri=True)
        except sqlite3.OperationalError as exc:
            last = exc
            if "unable to open" in str(exc):
                try:
                    return _open(path, readonly_uri=False)
                except sqlite3.Error as exc2:
                    last = exc2
        except sqlite3.Error as exc:
            last = exc
        if attempt < retries:
            time.sleep(OPEN_RETRY_S)
    raise PlaneUnreachable(f"plane db unreadable: {last}") from last


# ONE list of the terminal task events, feeding every SQL below — the
# package's TERMINAL_TASK_EVENTS pattern; OPEN_SQL assembled from it stays
# BYTE-IDENTICAL to queries.OPEN_ASSIGNMENTS_AT_SQL (pinned by test).
TERMINAL = ('completed', 'failed', 'cancelled', 'returned_blocked', 'superseded', 'reassigned', 'expired')
_TERMINAL = "(" + ",".join(f"'{e}'" for e in TERMINAL) + ")"
# Whether assignment `a` is CLOSED: a terminal task event lands on it
# directly, or — only for an id'd dispatch-log ref — on a SIBLING assignment
# sharing the same (assignee, source_ref) pair, the shape a re-dispatch under
# one task id takes (one terminal report closes every row that ever carried
# the id). Factored out (chunk M-B fold, F3) so OPEN_SQL below and
# FLEET_OPEN_SQL further down share ONE "is this row closed" in this file,
# rather than a second hand-typed copy that can drift: FLEET_OPEN_SQL used to
# test only `t.assignment_id = a.assignment_id`, which left the FIRST half of
# a re-dispatched pair open forever once the one terminal report landed on
# the SECOND (reproduced — the re-check timer kept asking about a task every
# reader else already called done). Byte-identical to the fragment
# `queries.OPEN_ASSIGNMENTS_AT_SQL` inlines — OPEN_SQL's own pin against that
# constant is what keeps this file's copy from forking.
#
# One NOT EXISTS per way a row closes (its own events; the assignments that
# share its ref, then theirs; the work item's cancels after it), each seeking
# its own column. Under one OR the planner could seek none of them and walked
# every task event for each row it tested (#2549). Each test repeats the
# terminal check, so together they close exactly the rows the OR closed. The
# CROSS JOIN keeps the sibling test on the assignments first: without planner
# statistics (#1620), SQLite drives it from the task events by kind. Binds:
# eight instants, all `at`; None = everything landed.
_TERMINAL_AS_OF = " AND t.event IN " + _TERMINAL + " AND (? IS NULL OR t.occurred_at <= ?)"
_SIBLING_CLOSURE = (
    "  AND NOT EXISTS (SELECT 1 FROM events t WHERE t.kind='task'"
    " AND t.assignment_id = a.assignment_id" + _TERMINAL_AS_OF + ")"
    "  AND NOT EXISTS (SELECT 1 FROM assignments s CROSS JOIN events t"
    " WHERE a.source_ref LIKE 'dispatch-log:%' AND a.source_ref NOT LIKE 'dispatch-log:sha:%'"
    " AND s.assignee_uid = a.assignee_uid AND s.source_ref = a.source_ref"
    " AND (? IS NULL OR s.occurred_at <= ?)"
    " AND t.kind='task' AND t.assignment_id = s.assignment_id" + _TERMINAL_AS_OF + ")"
    "  AND NOT EXISTS (SELECT 1 FROM events t WHERE t.kind='task'"
    " AND t.work_item_id = a.work_item_id AND t.ingest_seq > a.ingest_seq"
    " AND t.emitter='claudlobby.tasks.v1' AND t.event='cancelled' AND t.assignment_id IS NULL"
    + _TERMINAL_AS_OF + ")"
)
# THE deadline of assignment `a`, and when a manager last moved it (#2469):
# byte-identical twins of `queries.EFFECTIVE_DEADLINE_SQL` and
# `queries.DEADLINE_SET_AT_SQL`, where the rule is explained; OPEN_SQL's pin
# keeps all three from forking.
_NEWEST_DEADLINE_FACT = ("(SELECT {col} FROM events d WHERE d.kind='task'"
                         " AND d.event='deadline_changed' AND d.assignment_id = a.assignment_id"
                         " ORDER BY d.ingest_seq DESC LIMIT 1)")
EFFECTIVE_DEADLINE_SQL = ("NULLIF(COALESCE(" + _NEWEST_DEADLINE_FACT.format(col="IFNULL(d.deadline, '')")
                          + ", a.expected_by), '')")
DEADLINE_SET_AT_SQL = _NEWEST_DEADLINE_FACT.format(col="d.occurred_at")
OPEN_SQL = (
    "SELECT a.occurred_at, a.source_ref, a.assignment_id, " + EFFECTIVE_DEADLINE_SQL + ", "
    + DEADLINE_SET_AT_SQL + " FROM assignments a"
    " WHERE a.assignee_uid = ? AND (? IS NULL OR a.occurred_at <= ?)"
    + _SIBLING_CLOSURE +
    " ORDER BY a.occurred_at, a.ingest_seq"
)
#: HOW FAR BACK THE RECORD ACTUALLY GOES (#1658). Every windowed door renders
#: its answer as if the window were covered; on any host whose plane is younger
#: than the window -- every fleet in its first month, every fleet after a
#: cutover -- the number is an artifact of the record's age with nothing on the
#: surface saying so. Measured on this estate while filing: a `--since 14d` read
#: returned 325 rows over a record 2.2 DAYS old.
#:
#: PER FAMILY, not one global instant, because they genuinely differ: measured
#: here `system` reaches back 2.35d while `workstream` reaches 1.32d, so a
#: single number would overstate coverage for some doors and understate it for
#: others. `family=None` asks about the whole record.
#:
#: `ingested_at`, not the events' own `occurred_at`: the question is "how much
#: did this plane WITNESS", and a backfilled row with an old occurred_at is not
#: evidence that the window was observed.
COVERAGE_SQL = (
    "SELECT MIN(ingested_at), MAX(ingested_at), COUNT(*) FROM ingest_ledger"
    " WHERE (? IS NULL OR family = ?)"
)
#: The whole record's first and last row, in the order the ledger wrote them:
#: two reads by its key, however long the record is.
LEDGER_ENDS_SQL = (
    "SELECT (SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq LIMIT 1),"
    " (SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq DESC LIMIT 1)"
)


def coverage(conn: sqlite3.Connection, family: Optional[str] = None, *,
             count: bool = True) -> tuple[Optional[str], Optional[str], Optional[int]]:
    """``(first, last, rows)`` of the plane's record, optionally per family.

    ``(None, None, 0)`` for a plane that holds nothing -- which is a real and
    legitimate state (a fleet that has not recorded yet) and NOT the same as a
    plane that cannot be reached. Reachability is the caller's `connect` to
    answer; this only ever describes a plane it already opened.

    ``count=False`` is for a line that names a window, which prints no count:
    the whole record is then not walked, and ``rows`` is None.
    """
    if family is None and not count:
        first, last = conn.execute(LEDGER_ENDS_SQL).fetchone()
        return first, last, None
    row = conn.execute(COVERAGE_SQL, (family, family)).fetchone()
    if row is None:
        return None, None, 0
    return row[0], row[1], row[2] or 0


def _span_days(first: Optional[str], last: Optional[str]) -> Optional[float]:
    a, b = _epoch(first), _epoch(last)
    if a is None or b is None:
        return None
    return max(b - a, 0) / 86400.0


def coverage_line(first: Optional[str], last: Optional[str], rows: Optional[int],
                  window_s: Optional[float]) -> str:
    """The one wording every windowed door prints (#1658).

    **It is printed whether or not the window is covered, and that is the
    decision rather than an oversight.** A line that appears only when
    something is wrong makes its ABSENCE carry the all-clear -- and a surface
    that cannot distinguish "I checked and it is fine" from "I could not see"
    is the exact defect this exists to close. Stating coverage every time costs
    one line and makes the denominator visible, which is the standard the rest
    of this estate is held to.

    It STATES, it does not refuse. A door that refused whenever the window
    exceeded the record would be useless on a young fleet -- which is every new
    install -- and would train people to pass `--since` values they know will
    work, hiding the very fact the line exists to surface. Refusal stays
    reserved for a plane that cannot be REACHED, which is a different question
    and already answered at rc 3.
    """
    if rows == 0 or first is None:
        return "coverage: the plane holds no rows for this read yet"
    span = _span_days(first, last)
    start = first[:16].replace("T", " ") + "Z"
    if window_s is None or span is None:
        return f"coverage: record starts {start}" + ("" if rows is None else f" ({rows} row(s))")
    win_d = window_s / 86400.0
    if span + 1e-9 >= win_d:
        return f"coverage: full {_fmt_days(win_d)} window (record starts {start})"
    pct = 100.0 * span / win_d if win_d else 0.0
    return (f"coverage: {_fmt_days(span)} of the {_fmt_days(win_d)} window"
            f" — the record starts {start} ({pct:.0f}%)")


def _fmt_days(d: float) -> str:
    # hours up to and including a day: "full 24h window" is what a caller who
    # typed --since 24h expects to read back, not "full 1.0d window".
    if d <= 1.0:
        h = d * 24
        return f"{h:.0f}h" if abs(h - round(h)) < 0.05 else f"{h:.1f}h"
    return f"{d:.1f}d"


ROSTER_SQL = "SELECT alias, uid, kind FROM identity_registry WHERE alias LIKE ?"
# The bot's last sign of life: a linked `progress` task event OR the
# `report_status` marker an id-less progress report lands on the actor (the
# legacy grace deferred on any progress report BY BOT, and a progress report
# resolves no id — F18 R2a). Both halves span EVERY uid of the bot (`%s` =
# the marks): a case-variant alias mints a second actor, and a grace bound to
# the first one paged a live, reporting worker (the adversarial lens).
# Each half seeks per uid, never a whole kind (#2549). Without planner
# statistics (#1620), SQLite walks idx_events_kind_seq for the task half once a
# bot has three uids, and for the marker half at two: `+e.kind` keeps the task
# half off it, and INDEXED BY keeps the marker half on idx_events_subject. No
# index holds the event name, so the task half still reads every event the bot
# acted and the marker half every system event about the bot. The brief shows
# the time it finds; `past_due_rows` needs only the grace, and asks
# RECENT_PROGRESS_SQL. Params: (*uids, at, *uids, at).
LAST_PROGRESS_SQL = (
    "SELECT MAX(t) FROM ("
    "SELECT e.occurred_at AS t FROM events e WHERE +e.kind = 'task' AND e.event = 'progress'"
    " AND e.actor_uid IN (%s) AND e.occurred_at <= ?"
    " UNION ALL"
    " SELECT e.occurred_at FROM events e INDEXED BY idx_events_subject"
    " WHERE e.kind = 'system' AND e.event = 'report_status'"
    " AND e.subject_uid IN (%s) AND json_extract(e.detail, '$.status') = 'progress' AND e.occurred_at <= ?)"
)
# The same two halves inside one window, all that the grace asks about. The
# task half seeks it in the bot's own events, the marker half in the
# system events of its fleet, under which its report landed: `+e.subject_uid`
# keeps it off idx_events_subject, which stands in landing order and not by
# instant. Params: (*uids, since, at, fleet_uid, since, at, *uids).
RECENT_PROGRESS_SQL = (
    "SELECT MAX(t) FROM ("
    "SELECT e.occurred_at AS t FROM events e WHERE +e.kind = 'task' AND e.event = 'progress'"
    " AND e.actor_uid IN (%s) AND e.occurred_at BETWEEN ? AND ?"
    " UNION ALL"
    " SELECT e.occurred_at FROM events e WHERE e.kind = 'system' AND e.fleet_uid = ?"
    " AND e.occurred_at BETWEEN ? AND ? AND e.event = 'report_status' AND +e.subject_uid IN (%s)"
    " AND json_extract(e.detail, '$.status') = 'progress')"
)
DISPATCH = "dispatch-log:"
IDLESS = DISPATCH + "sha:"
WORK_ITEM_SQL = "SELECT work_item_id FROM assignments WHERE assignment_id = ?"


def _epoch(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except ValueError:
        return None


def roster(conn: sqlite3.Connection, fleet: str) -> dict[str, dict]:
    """bot (lower-cased key, the legacy bot key) → {"uids": [...], "actor": uid|None}
    from ONE registry scan: every identity whose alias is ``bot:<fleet>/<name>``.
    Empty = the plane holds no bot of this fleet at all."""
    prefix = f"bot:{fleet}/"
    out: dict[str, dict] = {}
    for alias, uid, kind in conn.execute(ROSTER_SQL, (prefix + "%",)):
        if not alias.startswith(prefix):
            continue
        entry = out.setdefault(alias[len(prefix):].lower(), {"uids": [], "actor": None})
        entry["uids"].append(uid)
        if kind == "actor" and entry["actor"] is None:
            entry["actor"] = uid
    return out


def bot_entry(conn: sqlite3.Connection, fleet: str, bot: str) -> Optional[dict]:
    """One bot's registry entry (case-insensitive alias, like the legacy bot key)."""
    return roster(conn, fleet).get(bot.lower())


def open_assignments(conn: sqlite3.Connection, fleet: str, bot: str, at: Optional[str] = None,
                     *, entry: Optional[dict] = None) -> list[tuple]:
    """The bot's OPEN assignments as of *at* (None = everything landed), oldest
    first: (occurred_at, source_ref, assignment_id, expected_by, deadline_set_at),
    the deadline being the newest deadline fact's, else the dispatch's (#2469)."""
    entry = entry if entry is not None else bot_entry(conn, fleet, bot)
    out: list[tuple] = []
    for uid in (entry or {}).get("uids", []):
        # the uid, then `at` for the row's own bound and the open test's eight
        out.extend(tuple(r) for r in conn.execute(OPEN_SQL, (uid,) + (at,) * 10))
    out.sort(key=lambda r: (r[0] or ""))
    return out


def _task_id(source_ref: Optional[str]) -> Optional[str]:
    if source_ref and source_ref.startswith(DISPATCH) and not source_ref.startswith(IDLESS):
        return source_ref[len(DISPATCH):]
    return None


def open_rows(conn: sqlite3.Connection, fleet: str, bot: str, at: Optional[str] = None,
              *, entry: Optional[dict] = None) -> list[tuple[int, Optional[int], str]]:
    """The legacy ``open_dispatches`` tuple shape — (dispatched_at, expected_by,
    task_id), oldest first — from the plane: the open LIST is id'd rows only
    (a row with no legacy task id, a ``sha:`` ref or none, is left out)."""
    out: list[tuple[int, Optional[int], str]] = []
    for occurred_at, source_ref, _asg, expected_by, _set in open_assignments(conn, fleet, bot, at, entry=entry):
        tid = _task_id(source_ref)
        if tid is None:
            continue
        da = _epoch(occurred_at)
        if da is None:
            continue
        out.append((da, _epoch(expected_by), tid))
    return out


def open_idless_assignments(conn: sqlite3.Connection, fleet: str, bot: str,
                            at: Optional[str] = None, *, entry: Optional[dict] = None
                            ) -> list[tuple[str, str]]:
    """(work_item_id, assignment_id) for every OPEN id-less dispatch of the bot
    (a ``sha:``-keyed assignment), oldest first — what the report door closes
    on the bot's next terminal report, as the legacy ledger closes id-less
    rows by any later terminal report."""
    out: list[tuple[str, str]] = []
    for _at, source_ref, asg, _exp, _set in open_assignments(conn, fleet, bot, at, entry=entry):
        if source_ref and source_ref.startswith(IDLESS):
            wi = conn.execute(WORK_ITEM_SQL, (asg,)).fetchone()
            out.append((wi[0] if wi else "", asg))
    return out


# --- historical task-id lookup, retained for plane-lookup diagnostics -------
# This resolves every open assignment carrying a legacy dispatch id. A repeated
# id can match multiple rows; the caller must not treat newest-first order as
# authority to select one. Open closes per ASSIGNMENT, not per display id.
#
# The legacy lookup remains byte-identical to `queries.OPEN_BY_TASK_REF_SQL`,
# pinned by test: a bash door cannot import the package. Canonical Task
# mutations use the scoped task-state reducer, not this source-ref lookup.
_NT_A = (
    " NOT EXISTS (SELECT 1 FROM events t WHERE t.kind='task'"
    "   AND t.assignment_id = a.assignment_id AND t.event IN " + _TERMINAL + ")"
    " AND NOT EXISTS (SELECT 1 FROM events t WHERE t.kind='task'"
    "   AND t.emitter='claudlobby.tasks.v1' AND t.event='cancelled'"
    "   AND t.assignment_id IS NULL AND t.work_item_id=a.work_item_id"
    "   AND t.ingest_seq>a.ingest_seq)"
)
# Split into COLUMNS and FROM (chunk M-B) so the fleet-scoped read below can
# ask for two more columns off the SAME joins rather than carrying a second
# copy of them. The assembled `_OPEN_ROW_SELECT` is unchanged BYTE FOR BYTE —
# `TASK_OPEN_SQL` is pinned identical to `queries.OPEN_BY_TASK_REF_SQL`, keeping
# this historical lookup's definition of "open under this id" in one shape.
_OPEN_ROW_COLS_SQL = (
    "a.work_item_id, a.assignment_id, a.dispatch_msg_id, a.occurred_at,"
    " w.title, i.alias AS assignee, m.alias AS assigned_by, f.alias AS fleet"
)
_OPEN_ROW_FROM = (
    " FROM assignments a"
    " LEFT JOIN work_items w ON w.work_item_id = a.work_item_id"
    " LEFT JOIN identity_registry i ON i.uid = a.assignee_uid"
    " LEFT JOIN identity_registry m ON m.uid = a.assigned_by_uid"
    " LEFT JOIN identity_registry f ON f.uid = a.fleet_uid"
)
_OPEN_ROW_SELECT = "SELECT " + _OPEN_ROW_COLS_SQL + _OPEN_ROW_FROM
TASK_OPEN_SQL = (
    _OPEN_ROW_SELECT + " WHERE a.source_ref = ? AND" + _NT_A
    + " ORDER BY a.ingest_seq DESC")
_OPEN_ROW_COLS = ("work_item_id", "assignment_id", "dispatch_msg_id",
                  "occurred_at", "title", "assignee", "assigned_by", "fleet")


def open_assignments_for_task(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    """One dict per OPEN assignment stamped ``dispatch-log:<task_id>``, newest
    first — the `_OPEN_ROW_COLS` keys. Empty = nothing open under that id
    (which is NOT the same as no such id: a closed one answers empty too, and
    the caller says so)."""
    return [dict(zip(_OPEN_ROW_COLS, r))
            for r in conn.execute(TASK_OPEN_SQL, (DISPATCH + task_id,))]


# --- resolve ONE assignment by its id (the acts' asg-first door, #1492) -------
# The re-check digest hands a manager `asg_` ids, and an id-less row has no task
# id to name — its real key is the content hash in ``source_ref``. `task-act.sh`
# takes what the sweep gives: it resolves an ``asg_`` id to the row's OWN
# dispatch key here and acts through the by-task-id path, so the act stamps the
# row's real ``dispatch-log:sha:<hex>`` provenance rather than a fabricated
# ``dispatch-log:asg_...``. `open_only` uses the SAME "no terminal task event"
# fragment the by-task-id lookup does (``_NT_A``), so a closed asg answers empty
# exactly as a closed task id does; the ANY form is what a refusal reads to name
# the sha key even for a row it will not act on.
_ASG_ROW_COLS = ("work_item_id", "assignment_id", "dispatch_msg_id",
                 "source_ref", "assignee", "fleet", "session_uid")
# Match raw assignment history in task_state. Its scope checks still decide
# whether a task is actionable, even when another fleet recorded the last event.
_ASG_ROW_SELECT = (
    "SELECT a.work_item_id, a.assignment_id, a.dispatch_msg_id, a.source_ref,"
    " i.alias AS assignee, f.alias AS fleet,"
    " (SELECT e.session_uid FROM events e WHERE e.kind='task'"
    " AND e.assignment_id=a.assignment_id AND e.session_uid IS NOT NULL"
    " ORDER BY e.ingest_seq DESC LIMIT 1) AS session_uid"
    " FROM assignments a"
    " LEFT JOIN identity_registry i ON i.uid = a.assignee_uid"
    " LEFT JOIN identity_registry f ON f.uid = a.fleet_uid"
    " WHERE a.assignment_id = ?")


def assignment_by_id(conn: sqlite3.Connection, asg_id: str, *, open_only: bool = True
                     ) -> Optional[dict]:
    """The one assignment row for ``asg_id`` (#1492) — the ``_ASG_ROW_COLS``
    keys. None when no such assignment, or (with ``open_only``) when it already
    carries a terminal task event, the same way ``open_assignments_for_task``
    answers empty for a closed task id."""
    sql = _ASG_ROW_SELECT + (" AND" + _NT_A if open_only else "")
    row = conn.execute(sql, (asg_id,)).fetchone()
    return dict(zip(_ASG_ROW_COLS, row)) if row is not None else None


def last_progress_epoch(conn: sqlite3.Connection, uids: list[str], now: int) -> Optional[int]:
    """The watchdog's last per-bot progress, including id-less report markers."""
    if not uids:
        return None
    # Read to the end of now's second; stored instants may carry microseconds (#1789).
    at = datetime.fromtimestamp(now, timezone.utc).replace(microsecond=999999).isoformat()
    marks = ",".join("?" * len(uids))
    row = conn.execute(LAST_PROGRESS_SQL % (marks, marks), (*uids, at, *uids, at)).fetchone()
    return _epoch(row[0]) if row and row[0] else None


def recent_progress_epoch(conn: sqlite3.Connection, fleet: str, uids: list[str], now: int,
                          within: int) -> Optional[int]:
    """``last_progress_epoch`` when it is at most *within* seconds old, else None, read from that
    window alone. Every report is stamped in UTC, so the window's ends compare as text."""
    if not uids:
        return None
    since = datetime.fromtimestamp(now - within, timezone.utc).isoformat()
    at = datetime.fromtimestamp(now, timezone.utc).replace(microsecond=999999).isoformat()
    marks = ",".join("?" * len(uids))
    # no identity: the fleet itself recorded nothing yet, so no marker either
    own = conn.execute(FLEET_UID_SQL, (fleet,)).fetchone() or (None,)
    row = conn.execute(RECENT_PROGRESS_SQL % (marks, marks),
                       (*uids, since, at, own[0], since, at, *uids)).fetchone()
    return _epoch(row[0]) if row and row[0] else None


# When an assignment's instructions were last typed to its bot, or may have been: a failed attempt typed nothing. A delivery
# is a `task` message that names the assignment. Both indexes are named: without planner statistics SQLite takes others.
INSTRUCTIONS_TYPED_SQL = (
    "SELECT MAX(e.occurred_at) FROM communications c INDEXED BY idx_intents_work_item"
    " JOIN events e INDEXED BY idx_events_msg ON e.msg_id = c.msg_id"
    " WHERE c.work_item_id = ? AND c.assignment_id = ? AND c.command_type = 'task'"
    " AND e.kind = 'transmission' AND e.event <> 'failed'"
)


def instructions_typed_epoch(conn: sqlite3.Connection, task_id: str, assignment_id: str) -> Optional[int]:
    """When the newest attempt typed the assignment's instructions, or may have. None when none did."""
    row = conn.execute(INSTRUCTIONS_TYPED_SQL, (task_id, assignment_id)).fetchone()
    return _epoch(row[0]) if row and row[0] else None


def deadline_status(now: int, dispatched_at: int, expected_by: Optional[int],
                    last_progress: Optional[int], max_age: int, progress_grace: int,
                    deadline_set_at: Optional[int] = None) -> str:
    """Shared watchdog clock decision; caller owns lifecycle and orphan evidence.

    The expiry cap counts from the dispatch, or, once a manager has moved the
    deadline (*deadline_set_at*, #2469), from the later of that move and the
    deadline it set: a wait moved days out pages once when it passes, and is
    capped *max_age* after that."""
    if expected_by is None:
        return "no_deadline"
    if now <= expected_by:
        return "not_due"
    capped_from = dispatched_at if deadline_set_at is None else max(dispatched_at, deadline_set_at, expected_by)
    if max_age > 0 and now - capped_from > max_age:
        return "max_age_cap"
    if (progress_grace > 0 and last_progress is not None and dispatched_at < last_progress <= now
            and now - last_progress <= progress_grace):
        return "progress_grace"
    return "overdue"


# The verdicts `deadline_status` gives an open row past its deadline: `overdue`
# pages; the expiry cap and the progress grace leave a row past due, not paged.
PAST_DUE = ("overdue", "max_age_cap", "progress_grace")


def past_due_rows(conn: sqlite3.Connection, fleet: str, bot: str, *, now: int, max_age: int,
                  progress_grace: int, entry: Optional[dict] = None
                  ) -> list[tuple[int, int, int, Optional[str], str, str]]:
    """The bot's OPEN rows past their deadline, oldest first — (dispatched_at,
    expected_by, elapsed, task_id, assignment_id, verdict), the verdict one of
    PAST_DUE — from the plane, the watchdog's rules mirrored; task_id None for
    a row with no legacy id (the caller prints ``-``). A row the cap or the
    grace defers is listed too, so a caller can tell it from a row that
    closed (#2457)."""
    entry = entry if entry is not None else bot_entry(conn, fleet, bot)
    at = datetime.fromtimestamp(now, timezone.utc).replace(microsecond=999999).isoformat()
    uids = (entry or {}).get("uids", [])
    # The progress decides only the grace, which `deadline_status` reaches
    # after the deadline and the cap: a row it calls anything but overdue
    # without the progress gets the same verdict with it. So the progress is
    # read for the first row it could defer, and never for a bot with none
    # (#2549), and no further back than the grace reaches.
    @functools.cache
    def progress() -> Optional[int]:
        return recent_progress_epoch(conn, fleet, uids, now, progress_grace)

    out: list[tuple[int, int, int, Optional[str], str, str]] = []
    for occurred_at, source_ref, asg, expected_by, set_at in open_assignments(conn, fleet, bot, at, entry=entry):
        da, exp, moved = _epoch(occurred_at), _epoch(expected_by), _epoch(set_at)
        if da is None:
            continue
        verdict = deadline_status(now, da, exp, None, max_age, progress_grace, moved)
        if verdict == "overdue" and progress_grace > 0:
            verdict = deadline_status(now, da, exp, progress(), max_age, progress_grace, moved)
        if verdict in PAST_DUE:
            out.append((da, exp, now - exp, _task_id(source_ref), asg, verdict))
    return out


# The idle-worker check (chunk 7a, the last reader to get a plane path): per
# bot, the NEWEST report by the bot — of ANY status, exactly as the legacy
# rule reads the newest report row and only then asks whether it is terminal
# (a later `progress` means the worker is busy, not idle) — against the NEWEST
# assignment to it. Purely temporal; it never asks whether work is open. The
# report door lands every report as a `report` communication and, when it
# resolved an assignment, a task event; the communication is the newest-report
# fact (a report on nothing still counts, as its ledger row does), the task
# event beside it carries the status.
# Every per-bot query spans ALL of the bot's uids (a case-variant alias mints a
# second actor; the roster collapses them, so must the reads — the adversarial
# lens found a report under the second uid vanishing from the idle check).
_NEWEST_REPORT_SQL = (
    "SELECT c.occurred_at, c.source_ref, c.sender_uid, c.assignment_id, c.ingest_seq FROM communications c"
    " WHERE c.message_class = 'report' AND c.sender_uid IN (%s) AND (? IS NULL OR c.occurred_at <= ?)"
    " ORDER BY c.occurred_at DESC, c.ingest_seq DESC LIMIT 1"
)
LEGACY_TO_EVENT = {"completed": "completed", "failed": "failed", "blocked": "returned_blocked"}
REPORT_STATUS_EVENTS = ("completed", "failed", "returned_blocked", "progress")
NEWEST_ASSIGNMENT_SQL = (
    "SELECT a.occurred_at FROM assignments a WHERE a.assignee_uid IN (%s)"
    " AND (? IS NULL OR a.occurred_at <= ?) ORDER BY a.occurred_at DESC, a.ingest_seq DESC LIMIT 1"
)
# The task events that render as a legacy report STATUS. `cancelled` joined
# them with the withdraw door (chunk M-A, #1481): it was already terminal for
# the open set, so a withdrawn row left `--open` correctly while every status
# render showed the raw event name — the two vocabularies said different
# things about the same fact.
LEGACY_STATUS = {"completed": "completed", "failed": "failed",
                 "returned_blocked": "blocked", "cancelled": "cancelled"}


# --- the report ledger from the plane (cutover chunk C3) -------------------------
# A legacy report row {ts, bot, task_id, status, summary, pr_url, issues, skill,
# progress, artifact, task_anomaly, plane_msg_id} is a `report` communication
# (source_ref report-back:<msg>) plus the task event the door landed under the
# same ref — status, summary, pr_url, progress; the task id off the linked
# assignment's dispatch-log ref — else the report_status marker an id-less
# terminal note carries, else the body's own `[BOTREPORT] bot | status |
# summary | progress:N | pr:URL` under full capture. `ts` renders in the legacy
# form (UTC, seconds, `Z`) so every brief cursor keeps comparing correctly.
# THE definition of a fleet's reports — byte-identical to queries.FLEET_REPORTS_SQL
# (pinned): the room axis, sent by the fleet or addressed to it.
FLEET_REPORTS_SQL = (
    "SELECT c.occurred_at, c.msg_id, c.sender_uid, c.sender_alias, c.body, c.source_ref,"
    " c.ingest_seq, c.privacy, c.truncated, c.work_item_id, c.assignment_id"
    " FROM communications c"
    " WHERE c.message_class = 'report' AND (c.fleet_uid = ? OR c.recipient_fleet = ?)"
    " AND (? IS NULL OR c.occurred_at >= ?) AND (? IS NULL OR c.ingest_seq > ?)"
    " ORDER BY c.occurred_at, c.ingest_seq"
)
# A report door lands one companion fact right after each report, in the same
# batch: a task event on the report's assignment when it names one, else one
# report_status marker on the sender (a retry reuses the frozen event ids).
# No index holds an event's ref, so each lookup seeks by what is indexed: the
# assignment's task events, or the sender's system events after the report's
# own ingest_seq. Unanchored, they walk every task event in the plane, or every
# system event of the sender. A legacy report-back report naming no
# assignment still searches its ref (some landed a linked task event), through
# the sender's own events: `+e.kind` keeps it off idx_events_kind_seq.
_REPORT_STATUS_EVENT_SELECT = (
    "SELECT e.event, e.detail, a.source_ref FROM events e"
    " LEFT JOIN assignments a ON a.assignment_id = e.assignment_id"
    " WHERE e.source_ref = ? AND e.actor_uid = ?"
    " AND e.event IN ('completed', 'failed', 'returned_blocked', 'blocked_waiting', 'progress')"
)
_REPORT_STATUS_EVENT_SQL = (_REPORT_STATUS_EVENT_SELECT + " AND e.kind = 'task' AND e.assignment_id = ?"
                            " ORDER BY e.ingest_seq DESC LIMIT 1")
_LEGACY_REPORT_STATUS_EVENT_SQL = (_REPORT_STATUS_EVENT_SELECT + " AND +e.kind = 'task'"
                                   " ORDER BY e.ingest_seq DESC LIMIT 1")
_REPORT_MARKER_SQL = (
    "SELECT e.detail FROM events e"
    " WHERE e.kind = 'system' AND e.event = 'report_status' AND e.source_ref = ? AND e.subject_uid = ?"
    " AND e.ingest_seq > ? ORDER BY e.ingest_seq LIMIT 1"
)
REPORT_FIELDS = ("ts", "bot", "task_id", "status", "summary", "pr_url", "issues", "skill",
                 "progress", "artifact", "task_anomaly", "plane_msg_id", "pr_role",
                 "work_item_id", "assignment_id", "task_event", "report")


def legacy_ts(occurred_at: Optional[str]) -> str:
    """The legacy ledger's instant form: UTC, whole seconds, `Z`."""
    try:
        dt = datetime.fromisoformat((occurred_at or "").replace("Z", "+00:00"))
    except ValueError:
        return occurred_at or ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_report_body(body: Optional[str]) -> dict:
    """The fields the wire line carries: `[BOTREPORT] <bot> | <status> |
    <summary> [| progress:N] [| pr:URL] [| artifact:URL] …` — the door's own
    format (report-back.sh header). Empty when the capture policy stripped
    the body."""
    out: dict = {}
    if not body or "|" not in body:
        return out
    text = body.strip()
    if text.startswith("[BOTREPORT]"):
        text = text[len("[BOTREPORT]"):].strip()
    parts = [x.strip() for x in text.split(" | ")]
    if len(parts) >= 2:
        out["status"] = parts[1]
    if len(parts) >= 3:
        out["summary"] = parts[2]
    for extra in parts[3:]:
        key, _, val = extra.partition(":")
        if key in ("progress", "pr", "artifact", "issues", "skill") and val:
            out["pr_url" if key == "pr" else key] = val
    return out


def _report_companion(conn: sqlite3.Connection, ref: Optional[str], sender_uid: str,
                      assignment_id: Optional[str], seq: int) -> tuple[Optional[tuple], dict]:
    """The fact a report's door landed right after it: its task event (None when
    the report resolved nothing and left a marker), and that fact's detail."""
    if assignment_id:
        ev = conn.execute(_REPORT_STATUS_EVENT_SQL, (ref, sender_uid, assignment_id)).fetchone()
    elif (ref or "").startswith("report:"):
        ev = None                                  # an unlinked report's door landed a marker instead
    else:
        ev = conn.execute(_LEGACY_REPORT_STATUS_EVENT_SQL, (ref, sender_uid)).fetchone()
    if ev is not None:
        return ev, _report_detail(ev[1])
    marker = conn.execute(_REPORT_MARKER_SQL, (ref, sender_uid, seq)).fetchone()
    return None, _report_detail(marker[0]) if marker else {}


def report_rows(conn: sqlite3.Connection, fleet: str, *, since: Optional[str] = None,
                bot: Optional[str] = None, status: Optional[str] = None,
                since_seq: Optional[int] = None) -> list[dict]:
    """The fleet's reports, oldest first, with the historical display fields.

    ``report`` exposes the shared decoder's state/reason and exact typed payload
    (or None, never empty evidence). Canonical links and the recorded task event
    remain separate from report status: blocked_waiting and returned_blocked
    both report 'blocked', but have different task effects. Private keys: `_source`
    (`task_event` / `marker` / `body` — which leg named the status) and
    `_body_stripped` (the capture policy kept no body, so a report the plane
    holds only as a communication renders an empty summary — disclosed, never
    invented). The report codec is loaded only by this read capability; other
    native readers remain dependency-light until their package move."""
    from dataclasses import asdict
    decode_report_body = _selected_package_module("report_payload").decode_report_body

    uid = fleet_uid(conn, fleet)
    since = since_form(since)
    prefix = f"bot:{fleet}/"
    out: list[dict] = []
    # Fetch whole before each report runs companion queries (#1905): an open
    # cursor would hold one snapshot across the entire loop.
    for occurred_at, msg_id, sender_uid, sender_alias, body, ref, seq, privacy, truncated, work_id, assignment_id in conn.execute(
            FLEET_REPORTS_SQL, (uid, fleet, since, since, since_seq, since_seq)).fetchall():
        alias = sender_alias or ""
        # a sender on another fleet reads fleet/name — the fleet axis's rule
        name = alias.removeprefix(prefix) if alias.startswith(prefix) else alias.removeprefix("bot:")
        if bot and name.lower() != bot.lower():
            continue
        decoded = decode_report_body(body, privacy=privacy, truncated=bool(truncated))
        parsed = parse_report_body(body) if decoded.state == "legacy" else {}
        if decoded.payload is not None:
            payload = decoded.payload
            parsed = {"status": payload.status, "summary": payload.summary or payload.reason or "",
                      "pr_url": payload.pr_url or "", "pr_role": payload.pr_role or "",
                      "progress": str(payload.percent) if payload.percent is not None else "",
                      "artifact": ", ".join(payload.artifacts), "issues": ", ".join(payload.issues),
                      "skill": payload.skill or ""}
        row = {k: "" for k in REPORT_FIELDS}
        row.update({"ts": legacy_ts(occurred_at), "bot": name, "plane_msg_id": msg_id or "",
                    "summary": parsed.get("summary", ""), "pr_url": parsed.get("pr_url", ""),
                    "progress": parsed.get("progress", ""), "artifact": parsed.get("artifact", ""),
                    "issues": parsed.get("issues", ""), "skill": parsed.get("skill", ""),
                    "status": parsed.get("status", ""), "pr_role": parsed.get("pr_role", ""),
                    "work_item_id": work_id, "assignment_id": assignment_id, "task_event": None,
                    "report": {"state": decoded.state, "reason": decoded.reason,
                               "payload": asdict(decoded.payload) if decoded.payload is not None else None},
                    "_source": "body" if parsed else "none",
                    "_body_stripped": not body,
                    # the plane's ordering authority (§4) — what an ack points at
                    "_seq": seq})
        ev, data = _report_companion(conn, ref, sender_uid, assignment_id, seq)
        if ev is not None:
            event, _, dispatch_ref = ev
            row["status"] = "blocked" if event == "blocked_waiting" else LEGACY_STATUS.get(event, event)
            # Content is never recovered from a companion when capture withheld
            # the report. Metadata remains independently readable in that case.
            if privacy == "full" and (data.get("summary") or data.get("reason")):
                row["summary"] = data.get("summary") or data["reason"]
            row["task_id"] = _task_id(dispatch_ref) or (
                work_id if not (dispatch_ref or "").startswith("dispatch-log:") else "") or ""
            row["task_event"] = event
            row["_source"] = "task_event"
        elif data.get("status"):
            row["status"] = data["status"]
            row["_source"] = "marker" if not parsed else "body"
        for field in ("pr_url", "pr_role", "progress"):
            if data.get(field) is not None and data[field] != "":
                row[field] = str(data[field])
        if status and row["status"] != status:
            continue
        out.append(row)
    return out


def _report_detail(detail: Optional[str]) -> dict:
    """Read retained companion metadata; malformed content proves no fields."""
    try:
        data = json.loads(detail) if detail else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# The viewer's newest ack (chunk K, #1467): `fleet reports ack` records ONE
# `reports_acked` system event on the viewer's own actor, its detail the
# `ingest_seq` the ack reaches. Both anchors are matched (subject and actor),
# spanning EVERY uid the bot's alias variants minted (the R2a rule: a
# case-variant alias is a second actor, and an ack bound to one uid would read
# as "never acked" from the other).
NEWEST_ACK_SQL = (
    "SELECT json_extract(e.detail, '$.acked_through_seq') AS seq,"
    " json_extract(e.detail, '$.acked_through_ts') AS ts,"
    " json_extract(e.detail, '$.count') AS count,"
    " e.occurred_at AS acked_at, e.subject_alias AS acked_by, e.ingest_seq AS landed_seq"
    " FROM events e"
    " WHERE e.kind = 'system' AND e.event = 'reports_acked'"
    " AND (e.subject_uid IN ({ph}) OR e.actor_uid IN ({ph}))"
    " AND json_type(e.detail, '$.acked_through_seq') = 'integer'"
    " ORDER BY e.ingest_seq DESC LIMIT 1"
)


def ack_from_row(row) -> Optional[dict]:
    """A NEWEST_ACK_SQL row -> {seq, ts, count, acked_at, by, landed_seq}; the
    SQL already skipped rows with no readable cursor, so this only unpacks."""
    if row is None:
        return None
    seq, ts, count, acked_at, by, landed_seq = row
    return {"seq": int(seq), "ts": ts or legacy_ts(acked_at), "count": count,
            "acked_at": acked_at, "by": by, "landed_seq": landed_seq}


def newest_ack(conn: sqlite3.Connection, uids: list) -> Optional[dict]:
    """The newest readable ack among *uids* (a viewer's, or every actor of a
    fleet — the card's glance), or None when none of them ever acked."""
    if not uids:
        return None
    marks = ",".join("?" * len(uids))
    return ack_from_row(conn.execute(NEWEST_ACK_SQL.format(ph=marks), (*uids, *uids)).fetchone())


# The legacy report statuses that END a task (the matcher's `_TERMINAL` in
# ledger terms): what an unacked list and the card count as needing a read.
# `cancelled` rides with the withdraw door (chunk M-A, #1481) so this set and
# `dispatch-overdue.py::_TERMINAL` keep naming the same statuses; no report
# carries it today (the door emits the task event, not a report), which is
# why adding it changes no live count.
TERMINAL_STATUSES = frozenset({"completed", "failed", "blocked", "cancelled"})


def unacked_rows(rows: list, acked_seq: Optional[int], terminal=TERMINAL_STATUSES) -> list[dict]:
    """The reports a read position has not reached: newer than the ack by
    `ingest_seq` (the ordering authority) and either terminal or of NO known
    status — a report the plane holds with no task fact still needs reading
    (fail toward showing more); a `progress` note is never unacked. THE one
    rule brief's list and the overview card share, so what the manager sees
    is exactly what the card counts and an ack clears both."""
    keep = [r for r in rows
            if (r.get("status") in terminal or not r.get("status"))
            and (acked_seq is None or (r.get("_seq") or 0) > acked_seq)]
    keep.sort(key=lambda r: (r.get("ts") or "", r.get("_seq") or 0))
    return keep


# The delivery verdict (#1876): did this bot receive exactly the bytes the sender
# recorded? delivered / truncated / altered / unconfirmed, or NULL with no
# submission. BYTE-IDENTICAL to queries.DELIVERY_STATUS_SQL, pinned by test (the
# OPEN_SQL rule), so the manager check-in and the plane view
# cannot disagree about a send. Format with ph = the msg_id placeholders.
# The receiver's fleet is proved by the event envelope plus the identity
# registry. Historical bare names are usable only within that fleet; a marker
# naming another fleet cannot turn a same-named bot into the intended recipient.
_RECEIPT_MATCH_SQL = (
    " e.kind='transmission' AND e.event='received'"
    " AND e.host_uid=c.host_uid AND e.fleet_uid=recipient_fleet.uid"
    " AND json_extract(e.detail, '$.destination') IN"
    " (recipient.alias, substr(recipient.alias, 5),"
    "  substr(recipient.alias, instr(recipient.alias, '/') + 1))"
)

# Separate destination history from per-message proof, so view batches do not
# perform a destination-wide scan for every communication they display.
_RECEIPT_PARTIES_SQL = (
    " FROM communications c"
    " LEFT JOIN identity_registry recipient ON recipient.kind='actor'"
    "  AND recipient.uid=c.recipient_uid AND recipient.alias=c.recipient_alias"
    " LEFT JOIN identity_registry recipient_fleet ON recipient_fleet.kind='fleet'"
    "  AND recipient.alias LIKE 'bot:%/%'"
    "  AND recipient_fleet.alias=substr(recipient.alias, 5, instr(recipient.alias, '/') - 5)"
)

RECEIPT_HISTORY_SQL = (
    "SELECT (SELECT e.ingest_seq FROM events e WHERE" + _RECEIPT_MATCH_SQL
    + " ORDER BY e.ingest_seq DESC LIMIT 1) IS NOT NULL"
    + _RECEIPT_PARTIES_SQL + " WHERE c.msg_id=?"
)

DELIVERY_SQL = (
    "SELECT c.msg_id AS msg_id, s.wire_bytes AS wire_bytes,"
    " r.received_bytes AS received_bytes,"
    " CASE"
    "  WHEN r.received_sha256 IS NOT NULL AND s.wire_sha256 IS NOT NULL"
    "   AND r.received_sha256 = s.wire_sha256 THEN 'delivered'"
    "  WHEN r.received_sha256 IS NOT NULL AND s.wire_bytes IS NOT NULL"
    "   AND r.received_bytes < s.wire_bytes THEN 'truncated'"
    "  WHEN r.received_sha256 IS NOT NULL AND s.wire_sha256 IS NOT NULL"
    "    THEN 'altered'"
    "  WHEN s.submitted THEN 'unconfirmed'"
    "  ELSE NULL"
    " END AS delivery, r.ingest_seq AS received_ingest_seq"
    + _RECEIPT_PARTIES_SQL +
    " LEFT JOIN ("
    "  SELECT e.ingest_seq, e.msg_id,"
    "   json_extract(e.detail, '$.received_sha256') AS received_sha256,"
    "   json_extract(e.detail, '$.received_bytes') AS received_bytes"
    "  FROM events e WHERE e.kind='transmission' AND e.event='received'"
    " ) r ON r.ingest_seq=(SELECT MAX(e.ingest_seq) FROM events e"
    "  WHERE e.msg_id=c.msg_id AND" + _RECEIPT_MATCH_SQL + ")"
    " LEFT JOIN ("
    "  SELECT e.ingest_seq, e.msg_id,"
    "   e.event IN ('pane_submitted','carrier_queued') AS submitted,"
    "   json_extract(e.detail, '$.wire_sha256') AS wire_sha256,"
    "   json_extract(e.detail, '$.wire_bytes') AS wire_bytes"
    "  FROM events e WHERE e.kind='transmission'"
    "   AND e.event IN ('pane_submitted','carrier_queued','unknown')"
    " ) s ON s.ingest_seq=COALESCE((SELECT MAX(e.ingest_seq) FROM events e"
    "  WHERE e.kind='transmission' AND e.event IN ('pane_submitted','carrier_queued')"
    "   AND e.msg_id=c.msg_id AND e.host_uid=c.host_uid AND e.fleet_uid IS c.fleet_uid),"
    " (SELECT MAX(e.ingest_seq) FROM events e"
    "  WHERE e.kind='transmission' AND e.event='unknown' AND e.carrier='tmux'"
    "   AND json_extract(e.detail, '$.wire_sha256') IS NOT NULL"
    "   AND e.msg_id=c.msg_id AND e.host_uid=c.host_uid AND e.fleet_uid IS c.fleet_uid))"
    " WHERE c.msg_id IN ({ph})"
)


# The recipient a report was addressed to, and when it was recorded.
_REPORT_RECIPIENT_SQL = "SELECT recipient_alias, occurred_at FROM communications WHERE msg_id = ?"


def reports_without_receipt(conn: sqlite3.Connection, fleet: str, bot: str, *, since: Optional[str] = None,
                            before: Optional[str] = None) -> tuple[list[tuple[str, str]], int]:
    """The reports to manager *bot* that nothing shows it has seen (#2842), oldest first: the message ID and the
    recorded instant of each. THE one rule of the check-in beat that comes early (`plane-lookup.py --checkin-early`)
    and of the digest of `task recheck`. A worker's report reaches its manager by one send, made right after the
    report is recorded, and nothing sends it again when that send is refused. A report counts when all of these hold:

    - *bot* has not acknowledged it: it is past its newest `reports_acked` and is terminal or has no known status
      (`unacked_rows`, the rule the brief's list and the overview card share; a progress note never counts).
    - It was addressed to *bot*.
    - It occurred after *bot*'s newest `checkin_triggered`. The beat stamps that row once it has sent `/checkin`, and
      the check-in then reads the unacknowledged reports, so it has shown every report from before the stamp.
    - Its notice has no receipt on the plane (`DELIVERY_SQL`, the stdlib twin of the delivery read the message doors
      use), and *bot* has recorded a receipt before (`RECEIPT_HISTORY_SQL`). When it never has, a missing receipt
      proves nothing: such reports are not listed, and the second value counts them.

    `since` and `before` narrow this to reports from the one instant on and from before the other. This reads
    committed rows only: a receipt still queued for ingest is the caller's to rule out."""
    newest = fleet_events(conn, fleet, bot=bot, event_type="checkin_triggered", descending=True, limit=1)
    entry = bot_entry(conn, fleet, bot)
    if entry is None:
        return [], 0      # no identity for the bot, so nothing was addressed to it
    ack = newest_ack(conn, entry["uids"])
    acked = ack["seq"] if ack else None
    starts = [at for at in (newest[0]["_occurred_at"] if newest else None, since_form(since)) if at]
    before = since_form(before)
    want = f"bot:{fleet}/{bot}".lower()
    mine = {}
    for row in unacked_rows(report_rows(conn, fleet, since=max(starts, default=None), since_seq=acked), acked):
        msg = row["plane_msg_id"]
        to = conn.execute(_REPORT_RECIPIENT_SQL, (msg,)).fetchone() if msg else None
        if to and (to[0] or "").lower() == want and (before is None or to[1] < before):
            mine[msg] = to[1]
    if not mine:
        return [], 0
    marks = ",".join("?" * len(mine))
    received = {r[0]: r[4] for r in conn.execute(DELIVERY_SQL.format(ph=marks), list(mine))}
    missing = [m for m in mine if received.get(m) is None]
    shown = [(m, mine[m]) for m in missing if conn.execute(RECEIPT_HISTORY_SQL, (m,)).fetchone()[0]]
    return shown, len(missing) - len(shown)


TASK_TEXTS_SQL = (
    "SELECT a.source_ref, w.title FROM assignments a"
    " JOIN work_items w ON w.work_item_id = a.work_item_id"
    " WHERE a.assignee_uid IN (%s) AND a.source_ref LIKE 'dispatch-log:%%'"
    " AND a.source_ref NOT LIKE 'dispatch-log:sha:%%'"
)


def task_texts(conn: sqlite3.Connection, fleet: str, bot: str) -> dict[str, str]:
    """{task_id: the dispatch text} for one bot from the plane — the work item's
    title IS the dispatch text (the door stores it whole). The supersede
    hint's reference comparison once read the dispatch log's `task` field;
    after the retirement that file is frozen."""
    entry = roster(conn, fleet).get(bot.lower())
    if not entry or not entry["uids"]:
        return {}
    marks = ",".join("?" * len(entry["uids"]))
    return {_task_id(ref): title for ref, title in conn.execute(TASK_TEXTS_SQL % marks, tuple(entry["uids"]))
            if _task_id(ref)}


# --- keepalive entries (cutover B2): what `claudlobby fleet uptime` reads ---------------
# The keepalive.log's (instant, state) pairs from the plane: the heartbeat
# samples the tick emits (BUSY / IDLE / UNKNOWN in the sample's value), the
# dead-session fact (`bot.session_up` = false → DOWN, which counts as no
# uptime like the log's gap), and the RESTART transitions the tick lands as
# `keepalive_restart` fleet events. The alias is matched case-insensitively
# (the tick's BOT_NAME vs the directory name uptime keys on). Left to choose,
# SQLite went through every sample and every system event: what it knows of the
# record's size can be missing, or be the size of its first few rows. So both
# name their index: the samples start at the bot, the restarts at the fleet's
# events since the window's start. The IDs stand in a subquery and not in a join,
# because before a join a newer SQLite can go through all samples to build a
# filter. A tick lands a restart under the fleet that its subject names. The
# restarts are read for the whole fleet, so a reader of several bots reads them
# once and hands them in for each bot.
HEARTBEAT_ENTRIES_SQL = (
    "SELECT m.occurred_at, m.metric, m.value FROM metric_samples m INDEXED BY idx_samples_subject"
    " WHERE m.subject_uid IN (SELECT uid FROM identity_registry WHERE lower(alias) = lower(?))"
    " AND m.metric IN ('bot.heartbeat', 'bot.session_up')"
    " AND m.occurred_at >= ? ORDER BY m.occurred_at, m.ingest_seq"
)
RESTART_EVENTS_SQL = (
    "SELECT lower(e.subject_alias), e.occurred_at FROM events e INDEXED BY idx_events_fleet_system"
    " WHERE e.kind = 'system' AND e.event = 'keepalive_restart'"
    " AND e.source_ref LIKE 'fleet-events:%' AND e.occurred_at >= ?"
    " AND e.fleet_uid IN (SELECT uid FROM identity_registry WHERE kind = 'fleet' AND lower(alias) = lower(?))"
)


def keepalive_restarts(conn: sqlite3.Connection, fleet: str, since: Optional[str]) -> dict[str, list[str]]:
    """{a bot's alias in lower case: [occurred_at]} for every restart in *fleet* since *since*, in one read."""
    out: dict[str, list[str]] = {}
    for alias, at in conn.execute(RESTART_EVENTS_SQL, (since_form(since) or "", fleet)):
        out.setdefault(alias, []).append(at)
    return out


def keepalive_entries(conn: sqlite3.Connection, fleet: str, bot: str, since: Optional[str],
                      restarts: Optional[dict[str, list[str]]] = None) -> list[tuple[str, str]]:
    """[(occurred_at, state)] for one bot since *since*, oldest first — the
    log's line pairs, from the plane. *restarts* is what `keepalive_restarts`
    gave for the same fleet and *since*; left out, it is read here."""
    alias = f"bot:{fleet}/{bot}"
    since = since_form(since) or ""
    out: list[tuple[str, str]] = []
    # fetched whole before parsing, the heartbeat_series rule (#1905)
    for at, metric, value in conn.execute(HEARTBEAT_ENTRIES_SQL, (alias, since)).fetchall():
        if metric == "bot.session_up":
            state = "DOWN"
        else:
            try:
                state = (json.loads(value) if value else {}).get("state") or "UNKNOWN"
            except ValueError:
                state = "UNKNOWN"
        out.append((at, state))
    if restarts is None:
        restarts = keepalive_restarts(conn, fleet, since)
    out.extend((at, "RESTART") for at in restarts.get(alias.lower(), ()))
    out.sort()
    return out


# --- the workstream registry from the plane (cutover A2) --------------------------
# the registry the door once wrote as workstreams.json, materialized from the plane: {updated, workstreams: {id:
# {id, fleet, title, project, status, owner_bot, next, task_ids, open_task_ids, refs,
# opened_ts, last_progress_ts, lease_expires_ts, renewals[, closed_ts, closed_by]}}}. The
# plane holds the construct (title, owner, project, opened instant) and the
# verb events the same door lands (progressed.next_step, renewed.renewed_until
# + note, blocked.note, closed.disposition, archived); an archived (pruned)
# workstream is absent from the registry, as the prune verb drops it. The lease
# of a never-renewed workstream is the opening instant plus the fleet's lease
# days — the door computed it from the same knob when it opened the row.
#
# Its tasks (#1053) are the tasks the reducer places in it, in admission order,
# with the state the task reducer gives them (`task_state.read_tasks`, loaded
# from the selected package as the escalation reader loads `task_queries`): a
# task's workstream is the one its newest move joined (`task_state.read_moves`),
# else the one it was admitted into. Those are the facts admit's join check
# reads, so the two cannot disagree about a close, and no copy of the rule
# lives here. A workstream that holds a task, or that a move took a task out of,
# and holds no open one reads closed: `done` if any task it holds completed,
# else `abandoned`, dated by the row that ended its last open task (a terminal
# fact, or the move that took it out) and closed by `task:<ID>`. A move counts
# as activity of both workstreams. A recorded close (the manager's `workstream close`) wins. The
# derived close also wins over a declared wait, as admit's refusal does: no
# task can join the workstream any more. A task the reducer cannot resolve has
# no terminal fact, so it keeps its workstream open. Each task's newest row
# counts as its workstream's progress.
WS_CONSTRUCTS_SQL = (
    "SELECT w.workstream_id, w.title, w.project_key, w.occurred_at, i.alias, w.goal FROM workstreams w"
    " LEFT JOIN identity_registry i ON i.uid = w.owner_uid"
    " WHERE w.fleet_uid = ? ORDER BY w.occurred_at, w.ingest_seq"
)
WS_EVENTS_SQL = (
    "SELECT e.workstream_id, e.event, e.occurred_at, e.renewed_until, e.detail, a.alias FROM events e"
    " LEFT JOIN identity_registry a ON a.uid = e.actor_uid"
    " WHERE e.kind = 'workstream' AND e.fleet_uid = ? ORDER BY e.ingest_seq"
)
WS_TASKS_SQL = (
    "SELECT work_item_id, workstream_id FROM work_items"
    " WHERE fleet_uid = ? AND workstream_id IS NOT NULL ORDER BY ingest_seq"
)


def _plus_days(iso: str, days: int) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    from datetime import timedelta
    return (dt + timedelta(days=days)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


EMPTY_REGISTRY = {"updated": "1970-01-01T00:00:00Z", "workstreams": {}}


def _task_instants(task):
    """Every instant the reducer holds for one task: its admission, its task
    events, and its assignments' rows and events."""
    yield task.occurred_at
    for event in task.history:
        yield event.occurred_at
    for assignment in task.assignments:
        yield assignment.occurred_at
        for event in assignment.history:
            yield event.occurred_at


def _file_tasks(conn: sqlite3.Connection, uid: str, entries: dict, tasks) -> str:
    """Fill each live entry's tasks and derive its close; return the newest
    task row's instant ("" when there is none). *tasks* is the fleet's reducer
    read that the caller already holds in this snapshot; None reads only the
    tasks of these entries and the tasks a move took into or out of one."""
    state = _selected_package_module("task_state")
    try:
        moves = state.read_moves(conn, fleet_uid=uid)
        if tasks is None:
            ids = {tid for tid, wid in conn.execute(WS_TASKS_SQL, (uid,)).fetchall() if wid in entries}
            ids.update(m.task_id for m in moves if m.joined in entries or m.left in entries)
            if not ids:
                return ""
            tasks = state.read_tasks(conn, fleet_uid=uid, task_ids=ids, moves=moves).tasks
    except ValueError as exc:
        raise PlaneUnreachable(f"task state unreadable: {exc}") from exc
    held: dict = {}
    for task in sorted(tasks, key=lambda t: t.ingest_seq):
        if task.workstream_id in entries:
            held.setdefault(task.workstream_id, []).append(task)
    touched: dict = {}
    for move in moves:
        for wid in {move.left, move.joined} & entries.keys():
            touched.setdefault(wid, []).append(move)
    newest = ""
    for wid in held.keys() | touched.keys():
        e = entries[wid]
        members, moved = held.get(wid, []), touched.get(wid, [])
        e["task_ids"] = [t.task_id for t in members]
        e["open_task_ids"] = [t.task_id for t in members if t.terminal_event is None]
        last = max([legacy_ts(at) for t in members for at in _task_instants(t)]
                   + [legacy_ts(m.occurred_at) for m in moved])
        e["last_progress_ts"] = max(e["last_progress_ts"], last)
        newest = max(newest, last)
        if e["status"] in ("done", "abandoned") or e["open_task_ids"]:
            continue
        ends = [(t.terminal_event.ingest_seq, t.terminal_event.occurred_at, t.task_id)
                for t in members]
        ends += [(m.ingest_seq, m.occurred_at, m.task_id) for m in moved if m.left == wid]
        if not ends:
            continue
        _seq, ended_at, ended_by = max(ends)
        e["status"] = ("done" if any(t.terminal_event.event == "completed" for t in members)
                       else "abandoned")
        e["closed_ts"] = legacy_ts(ended_at)
        e["closed_by"] = f"task:{ended_by}"
    return newest


def workstream_registry(conn: sqlite3.Connection, fleet: str, *, lease_days: int = 14,
                        or_empty: bool = False, tasks=None) -> dict:
    """The registry the door would have written, from the plane. A fleet the
    plane holds no identity for REFUSES (a wrong root is not 'nothing
    recorded') — except for the WRITER: the first open of a fresh fleet is
    exactly the call that must work, and the plane cannot hold the fleet's
    identity before its first row lands, so the door asks with or_empty and
    starts from the empty registry (F18 closure R1: there is no file to start
    from any more). *tasks* is the fleet's tasks from the task reducer, read
    by the caller in this snapshot (the brief reads them anyway); None reads
    the registry's own. Without a caller's transaction, the registry and its
    tasks are read in one snapshot of their own."""
    try:
        uid = fleet_uid(conn, fleet)
    except PlaneUnreachable:
        if or_empty:
            return {**json.loads(json.dumps(EMPTY_REGISTRY)), "archived": []}
        raise
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        return _registry(conn, uid, fleet, lease_days=lease_days, or_empty=or_empty, tasks=tasks)
    finally:
        if own:
            conn.rollback()


def _registry(conn: sqlite3.Connection, uid: str, fleet: str, *, lease_days: int,
              or_empty: bool, tasks) -> dict:
    prefix = f"bot:{fleet}/"
    entries: dict = {}
    for wid, title, project, opened, owner_alias, goal in conn.execute(WS_CONSTRUCTS_SQL, (uid,)):
        entries[wid] = {
            "id": wid, "fleet": fleet, "title": title or "",
            "project": project or None, "status": "active",
            "owner_bot": (owner_alias.removeprefix(prefix) if owner_alias and owner_alias.startswith(prefix)
                          else (owner_alias or None)),
            "next": goal or None, "task_ids": [], "open_task_ids": [],
            "refs": {"issues": [], "prs": []},
            "opened_ts": legacy_ts(opened), "last_progress_ts": legacy_ts(opened),
            "lease_expires_ts": _plus_days(opened or "", lease_days), "renewals": [],
        }
    newest = max((e["opened_ts"] for e in entries.values()), default="")
    archived: set = set()
    for wid, event, at, renewed_until, detail, actor in conn.execute(WS_EVENTS_SQL, (uid,)):
        e = entries.get(wid)
        if e is None:
            continue
        try:
            data = json.loads(detail) if detail else {}
        except ValueError:
            data = {}
        ts = legacy_ts(at)
        newest = max(newest, ts)
        if event == "progressed":
            e["last_progress_ts"] = ts
            e["lease_expires_ts"] = _plus_days(at or "", lease_days)
            if data.get("next_step"):
                e["next"] = data["next_step"]
        elif event == "renewed":
            if renewed_until:
                e["lease_expires_ts"] = legacy_ts(renewed_until)
            e["renewals"].append({"ts": ts, "note": data.get("note") or ""})
        elif event == "blocked":
            e["status"] = "blocked"
            e["blocked_at"] = ts
            e["blocked_note"] = data.get("note")
            e["waiting_on"] = data.get("waiting_on")
        elif event == "unblocked":
            e["status"] = "active"
            e.pop("blocked_at", None)
            e.pop("blocked_note", None)
            e.pop("waiting_on", None)
        elif event == "closed":
            e["status"] = data.get("disposition") or "done"
            e["closed_ts"] = ts
            if actor:
                e["closed_by"] = actor
        elif event == "archived":
            archived.add(wid)
    for wid in archived:
        entries.pop(wid, None)
    newest = max(newest, _file_tasks(conn, uid, entries, tasks))
    out = {"updated": newest, "workstreams": entries}
    if or_empty:
        # the WRITER's view carries the archived ids too: a construct id is
        # unique per fleet on the plane, so the slug dedup must see what was
        # pruned (found by the R1 gauntlet: a re-opened title re-minted the
        # archived id and ingest refused it)
        out["archived"] = sorted(archived)
    return out


def unassigned_rows(conn: sqlite3.Connection, fleet: str, *, now: int, idle_threshold: int = 0,
                    at: Optional[str] = None) -> dict[str, tuple[int, int, str, str]]:
    """The legacy ``unassigned_all`` shape — {bot: (reported_at, idle_seconds,
    task_id, status)} — from the plane: workers whose newest report is
    terminal and were never re-tasked afterwards (the #1024 mirror)."""
    out: dict[str, tuple[int, int, str, str]] = {}
    for bot, entry in roster(conn, fleet).items():
        uids = entry["uids"]
        if not uids:
            continue
        marks = ",".join("?" * len(uids))
        rep = conn.execute(_NEWEST_REPORT_SQL % marks, (*uids, at, at)).fetchone()
        if rep is None:
            continue
        rts = _epoch(rep[0])
        if rts is None:
            continue
        ev, data = _report_companion(conn, *rep[1:])
        status = ev[0] if ev else LEGACY_TO_EVENT.get(data.get("status"))
        if status not in ("completed", "failed", "returned_blocked"):
            continue                                   # the newest report is not terminal (progress, or a bare note)
        asg = conn.execute(NEWEST_ASSIGNMENT_SQL % marks, (*uids, at, at)).fetchone()
        last_d = _epoch(asg[0]) if asg and asg[0] else None
        if last_d is not None and last_d > rts:
            continue                                   # re-tasked after reporting: the loop is intact
        idle = now - rts
        if idle < 0 or idle < idle_threshold:
            continue
        out[bot] = (rts, idle, (_task_id(ev[2]) if ev else None) or "-", LEGACY_STATUS.get(status, status))
    return out


# The bot-events ledger from the plane (Phase B): every system event the
# fleet's `emit_fleet_event` door landed — selected by PROVENANCE (the
# source_ref prefix the door stamps, never an event-name list, so the plane's
# own machinery and a report door's marker can never leak in) and rendered
# back with UTC `ts` and the original wall clock in `ts_local`; other
# legacy row fields retain their contract. The door stamps occurred_at in UTC (`+00:00` once stored),
# so `since` — normalised to that form by since_form — compares lexically on
# the indexed column. fleet_events adds that bound only when it has one: written
# as `? IS NULL OR …`, no index serves it, and every row of the fleet is read.
# The filters ride in the SQL: brief asks for one bot's day.
FLEET_UID_SQL = "SELECT uid FROM identity_registry WHERE kind = 'fleet' AND alias = ? LIMIT 1"
RECORDED_FLEETS_SQL = "SELECT alias FROM identity_registry WHERE kind = 'fleet' AND alias <> '_host'"
FLEET_EVENTS_PREFIX = "fleet-events:"
FLEET_EVENTS_SQL = (
    "SELECT e.occurred_at, e.event, e.severity, e.subject_kind, e.subject_alias,"
    " e.detail, e.detail_truncated, e.event_id, e.ingest_seq FROM events e"
    " WHERE e.kind = 'system' AND e.fleet_uid = ? AND e.source_ref LIKE ?"
    " AND (? IS NULL OR e.event = ?)"
    " AND (? IS NULL OR e.event_id = ?)"
)
# A row's detail where it can be read, else an empty one, as legacy_event_row has it.
FLEET_EVENT_DETAIL = "CASE WHEN e.detail_truncated OR NOT json_valid(e.detail) THEN '{}' ELSE e.detail END"
# fleet-pulse's escalation, answered for EVERY critical type in one read (a
# sweep used to spawn this once per bot per type): which bots carry which
# critical fleet event strictly after the window start — the legacy grep's
# own compare — and when the latest landed. Critical = the severity the
# registry stamped at ingest, one definition.
ESCALATION_SQL = (
    "SELECT e.subject_alias, e.event, MAX(e.occurred_at) FROM events e"
    " WHERE e.kind = 'system' AND e.fleet_uid = ? AND e.source_ref LIKE ?"
    " AND e.severity = 'critical' AND e.subject_kind = 'actor' AND e.occurred_at > ?"
    " AND (? IS NULL OR e.event = ?)"
    " GROUP BY e.subject_alias, e.event"
)


def since_form(since: Optional[str]) -> Optional[str]:
    """A window start in the form the door STORES occurred_at in — UTC,
    isoformat (`Z` lands as `+00:00`) — so the lexical compare in the SQL is
    an instant compare: an aware instant is converted, a NAIVE one is the
    host's local clock (fleet-pulse's `date +%Y-%m-%dT%H:%M` window) and is
    converted from it. A string that is not an instant is refused, never
    compared as text."""
    if not since:
        return None
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"since must be an ISO instant, not {since!r}") from exc
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(timezone.utc).isoformat()


def fleet_uid(conn: sqlite3.Connection, fleet: str) -> str:
    """The fleet's identity uid. Every fleet-scoped row minted it at its first
    ingest, so a fleet the plane holds no identity for is a plane that never
    saw the fleet — a wrong root, refused rather than read as 'nothing recorded'."""
    row = conn.execute(FLEET_UID_SQL, (fleet,)).fetchone()
    if row is None:
        raise PlaneUnreachable(f"no identity for fleet {fleet!r} in the plane"
                               " — a wrong root is not 'nothing recorded'")
    return row[0]


def legacy_event_row(occurred_at, event, severity, subject_kind, subject_alias,
                     detail, truncated, fleet) -> dict:
    """One plane system event as the legacy ledger row it stands for. The
    private keys carry what the row never had: the registry-stamped severity,
    and whether the detail was truncated (then data is {} and disclosed)."""
    data = {}
    if detail and not truncated:
        try:
            data = json.loads(detail)
        except ValueError:
            data = {}
    prefix = f"bot:{fleet}/"
    if subject_kind == "fleet":
        bot = "fleet"
    elif subject_kind == "host":
        bot = "host"          # a host job's receipt (fleet "_host"): the retired file said "fleet"; the plane says host
    else:
        bot = (subject_alias or "?").removeprefix(prefix)
    # This module is also imported by stdlib-only shell doors: UTC display
    # uses datetime directly and does not require the installed package.
    try:
        at = datetime.fromisoformat((occurred_at or "").replace("Z", "+00:00"))
        ts = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if at.tzinfo else ""
    except (ValueError, OverflowError):
        ts = ""
    return {"ts": ts, "ts_local": data.get("legacy_ts"),
            "bot": bot, "type": event, "source": data.get("source") or "plane",
            "data": data.get("data") if isinstance(data.get("data"), dict) else {},
            "_severity": severity, "_truncated": bool(truncated)}


def public(row: dict) -> dict:
    """The legacy row shape, private keys stripped — one definition for the
    CLI, the package and the tests."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


def _rows_that_name(bot: str, fleet: str, named_in: dict[str, str], across_fleets: bool) -> tuple[str, list]:
    """The rows whose data names ``bot`` in the place that ``named_in`` gives for their type, as more SQL behind a
    first condition, with its values."""
    sql, values = "", []
    for place in dict.fromkeys(named_in.values()):
        types = [event for event, where in named_in.items() if where == place]
        sql += (f" OR e.event IN ({', '.join('?' * len(types))}) AND EXISTS (SELECT 1 FROM"
                f" json_each({FLEET_EVENT_DETAIL}, ?) named WHERE lower(named.value) = lower(?))")
        values += [*types, f"$.data.{place}", bot]
        record = place.rpartition(".")[0]
        if record and not across_fleets:
            sql += f" AND json_extract({FLEET_EVENT_DETAIL}, ?) = ?"
            values += [f"$.data.{record}.fleet", fleet]
    return sql, values


def fleet_events(conn: sqlite3.Connection, fleet: str, *, since: Optional[str] = None,
                 bot: Optional[str] = None, named_in: Optional[dict[str, str]] = None,
                 across_fleets: bool = False, event_type: Optional[str] = None,
                 event_id: Optional[str] = None, source: Optional[str] = None,
                 critical_only: bool = False, descending: bool = False,
                 after: Optional[tuple[str, int]] = None,
                 limit: Optional[int] = None) -> list[dict]:
    """One fleet event reader and renderer. Private callers retain oldest-first
    unbounded rows; the public page pushes every filter, cursor and limit into
    this query before rendering so a growing fleet cannot fill Python memory.

    ``bot`` keeps the rows recorded for that bot and, with ``named_in`` (the registry's SYSTEM_EVENT_NAMED_BOTS),
    those whose data names it: ``_match`` says "about" or "names", and is None without ``bot``. Where a row names a
    bot with its fleet, that is this fleet, or any with ``across_fleets``."""
    uid = fleet_uid(conn, fleet)
    alias = f"bot:{fleet}/{bot}" if bot and bot != "fleet" else None
    since = since_form(since)
    sql = FLEET_EVENTS_SQL
    params = [uid, FLEET_EVENTS_PREFIX + "%", event_type, event_type, event_id, event_id]
    if since is not None:
        sql += " AND e.occurred_at >= ?"
        params.append(since)
    if bot == "fleet":
        sql += " AND e.subject_kind = 'fleet'"
    elif bot:
        naming, values = _rows_that_name(bot, fleet, named_in or {}, across_fleets)
        sql += f" AND (lower(e.subject_alias) = lower(?){naming})"
        params += [alias, *values]
    if source is not None:
        # legacy_event_row treats truncated/malformed detail or an empty source
        # as 'plane'. Match that renderer before applying the SQL page bound.
        sql += (" AND (CASE WHEN e.detail_truncated OR NOT json_valid(e.detail)"
                " THEN 'plane' ELSE COALESCE(NULLIF(json_extract(e.detail, '$.source'), ''),"
                " 'plane') END) = ?")
        params.append(source)
    if critical_only:
        sql += " AND e.severity = 'critical'"
    if after is not None:
        sql += " AND (e.occurred_at, e.ingest_seq) < (?, ?)"
        params.extend(after)
    sql += (" ORDER BY e.occurred_at DESC, e.ingest_seq DESC" if descending
            else " ORDER BY e.occurred_at, e.ingest_seq")
    if limit is not None:
        if type(limit) is not int or limit < 1:
            raise ValueError("event limit must be a positive integer")
        sql += " LIMIT ?"
        params.append(limit)
    rows = []
    for row in conn.execute(sql, params):
        rendered = legacy_event_row(*row[:7], fleet)
        about = not alias or (row[4] or "").lower() == alias.lower()
        rendered.update(_event_id=row[7], _ingest_seq=row[8], _occurred_at=row[0],
                        _match=("about" if about else "names") if bot else None)
        rows.append(rendered)
    return rows


def recorded_fleets(conn: sqlite3.Connection) -> list[str]:
    """Every fleet the record holds, with or without a folder here; not the computer's own ``_host``."""
    return [alias for alias, in conn.execute(RECORDED_FLEETS_SQL)]


def every_fleet_events(conn: sqlite3.Connection, *, limit: int, **filters) -> list[dict]:
    """``fleet_events`` over every recorded fleet, newest first, each row with its ``_fleet``.

    One query for each fleet, so each keeps the fleet index and stops at ``limit``. The pages are merged on
    (occurred_at, ingest_seq): ``ingest_seq`` is one sequence for the whole record, so one cursor serves all.
    A bot is asked for by its name in every fleet, so a row that names one of another fleet counts too."""
    rows = []
    for fleet in recorded_fleets(conn):
        for row in fleet_events(conn, fleet, descending=True, limit=limit, across_fleets=True, **filters):
            row["_fleet"] = fleet
            rows.append(row)
    rows.sort(key=lambda row: (row["_occurred_at"], row["_ingest_seq"]), reverse=True)
    return rows[:limit]


def escalation(conn: sqlite3.Connection, fleet: str, window_start: Optional[str], *,
               event_type: Optional[str] = None) -> dict[tuple[str, str], str]:
    """{(bot, type): latest_instant} for every bot carrying a CRITICAL fleet
    event strictly after *window_start* — fleet-pulse's escalation question,
    every type at once (or one, with *event_type*)."""
    uid = fleet_uid(conn, fleet)
    prefix = f"bot:{fleet}/"
    return {(alias.removeprefix(prefix), ev): at
            for alias, ev, at in conn.execute(
                ESCALATION_SQL, (uid, FLEET_EVENTS_PREFIX + "%", since_form(window_start) or "",
                                 event_type, event_type))
            if alias and alias.startswith(prefix)}


# --- the OPEN escalations of a fleet ------------------------------------------
def escalated_rows(conn: sqlite3.Connection, fleet: str, *, root: str) -> list[dict]:
    """Canonical open raises, including queued work with no assignment yet, each
    with whether it still ``waits`` for a person and, while it does, the
    ``choices`` it offers.

    The Task reducer and query own lifecycle and escalation selection, and
    ``task_questions`` owns whether a question was answered or taken back: the
    inbox's own decision. A raise whose end cannot be read waits. Ended ones are
    listed too, so that the pulse keeps the marks of those it has paged. Only the
    tasks that were ever raised are read: a blocking reducer issue in one of them
    is unavailable evidence, never an empty page, and one in any other task has
    no say here, except a task move that cannot be read.
    """
    uid = fleet_uid(conn, fleet)
    states = _selected_package_module("task_state")
    queries = _selected_package_module("task_queries")
    waiting, offered = set(), {}
    try:
        snapshot = states.read_raised_tasks(conn, fleet_uid=uid)
        page = queries.task_escalations_from_snapshot(snapshot)
        if any(issue.blocking for issue in page.issues):
            raise PlaneUnreachable("task escalation state has unresolved blocking history")
        if page.items:  # a fleet with nothing raised loads and reads no more
            questions = _selected_package_module("task_questions")
            found, _unread = questions.waiting_questions(conn, snapshot, root=os.path.realpath(root))
            waiting = {item.event_id for item in found}
            offered = questions.offered_choices(conn, waiting) if waiting else {}
    except ValueError as exc:
        raise PlaneUnreachable(f"task escalation state unreadable: {exc}") from exc
    return [{"event_id": item.event_id, "assignment_id": item.assignment_id,
             "task_id": item.task_id, "by": item.by or "-",
             "occurred_at": item.occurred_at, "question": item.question or "",
             "waits": item.event_id in waiting, "choices": offered.get(item.event_id, ())}
            for item in page.items]


# --- the legacy assignment menu facts (chunk M-B, #1481) ---------------------
# The row's own history (`menu_facts`) and the fleet's open assignments
# (`fleet_open_rows`) remain separate from canonical task-recheck's receipt
# owner. Readers using these legacy rows must not infer an unrecorded action.
#
# `NEWEST_TASK_IGNORED` is the package's constant (`queries.NEWEST_TASK_IGNORED`,
# pinned equal): `supplied_id_not_open` is a JOIN anomaly, not a lifecycle
# state, so it never counts as the row's newest word. The escalation's window
# additionally skips `nudged` — a nudge is an ASK, not an ANSWER (the M-A fold's
# F1), and reading the two arms through ONE window silently extinguishes an
# escalation the moment anyone nudges the row — and a manager's
# `deadline_changed` (#2469), which answers no human either.
NEWEST_TASK_IGNORED = ("supplied_id_not_open",)
ESCALATION_IGNORED = NEWEST_TASK_IGNORED + ("nudged", "deadline_changed")
_ESC_SKIP = ",".join(f"'{e}'" for e in ESCALATION_IGNORED)

def _newest_task_sql(ignore: tuple) -> str:
    """The row's newest task event inside a window, for a SET of assignments —
    the batched twin of `queries._newest_task`, whose per-row correlated form
    is right for a query already scanning `assignments`."""
    skip = ",".join(f"'{e}'" for e in ignore)
    return (
        "SELECT e.assignment_id, e.event, e.occurred_at,"
        " json_extract(e.detail, '$.by'), json_extract(e.detail, '$.question')"
        " FROM events e WHERE e.kind = 'task' AND e.assignment_id IN (%s)"
        " AND e.ingest_seq = (SELECT n.ingest_seq FROM events n WHERE n.kind = 'task'"
        "   AND n.assignment_id = e.assignment_id"
        f"   AND n.event NOT IN ({skip})"
        "   ORDER BY n.ingest_seq DESC LIMIT 1)"
    )


MENU_NEWEST_SQL = _newest_task_sql(NEWEST_TASK_IGNORED)     # the nudge's window
MENU_ANSWER_SQL = _newest_task_sql(ESCALATION_IGNORED)      # the escalation's
# Last progress ON THIS ROW. Deliberately not the bot's own newest progress
# (`RECENT_PROGRESS_SQL`, which the watchdog's grace uses): that one spans every
# uid of the bot and answers "is this worker alive", and borrowing it here would
# report movement on a row nobody has touched — the menu's whole question.
MENU_PROGRESS_SQL = (
    "SELECT e.assignment_id, MAX(e.occurred_at) FROM events e"
    " WHERE e.kind = 'task' AND e.event = 'progress' AND e.assignment_id IN (%s)"
    " GROUP BY e.assignment_id"
)
# The FLEET's open rows: scoped by the assignment's own `fleet_uid`, which is
# the DISPATCHING fleet — the manager's, not the assignee's. That is the scope
# `escalated_rows` already uses and for its reason: the row belongs to whoever
# dispatched it, and 44.6% of dispatch traffic crosses fleets, so a roster walk
# over assignees would hand a manager's stale rows to the wrong fleet's timer
# and hide them from their own.
#
# Closure is `_SIBLING_CLOSURE` — OPEN_SQL's own test, shared rather than
# copied (chunk M-B fold, F3). It used to be `_NT_A` (terminal-on-THIS-
# assignment only), which disagreed with every other reader's definition of
# "open" on exactly the shape a manager re-dispatching under one task id
# produces: two assignments sharing a `dispatch-log:<id>` source_ref, one
# terminal report landing on whichever one `plane-lookup.py` resolved as
# newest. `OPEN_SQL`/`OPEN_ASSIGNMENTS_AT_SQL` correctly call the WHOLE task
# closed the moment either half gets a terminal event; `_NT_A` left the OTHER
# half open forever, so the re-check timer kept naming a task the matcher and
# the brief already called done (reproduced). `_SIBLING_CLOSURE` needs no
# `assignee_uid` scope of its own — the sibling subquery inside it is already
# scoped to `a.assignee_uid`, independent of whatever scopes the OUTER query
# (here, the fleet; in OPEN_SQL, the same assignee) — so it composes with
# EITHER outer scope with no change of meaning.
FLEET_OPEN_SQL = (
    "SELECT " + _OPEN_ROW_COLS_SQL + ", a.source_ref, a.expected_by" + _OPEN_ROW_FROM
    + " WHERE a.fleet_uid = ?"
    + _SIBLING_CLOSURE
    + " ORDER BY a.occurred_at, a.ingest_seq")
FLEET_OPEN_COLS = _OPEN_ROW_COLS + ("source_ref", "expected_by")
# SQLITE_MAX_VARIABLE_NUMBER is 999 on the stock builds the estate ships with,
# so every IN-list read below is chunked. A fleet holding 22 open rows never
# reaches it; a year of history does.
_IN_CHUNK = 400


def _chunks(items: list, size: int = _IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _marks(n: int) -> str:
    return ",".join("?" * n)


def menu_facts(conn: sqlite3.Connection, assignment_ids: list) -> dict[str, dict]:
    """assignment_id → {"last_progress_at", "escalated", "nudged"} for the rows
    named, and nothing for a row with no such facts.

    `escalated` is {question, by, at} only while `escalated` is the row's newest
    word inside the ESCALATION window, `nudged` is {by, at} only while `nudged`
    is its newest inside the nudge window — the two arms of
    `queries.ATTENTION_ARMS`, read here so the timer and the brief say what the
    card says. A missing `by` / `question` is None rather than invented: a
    metadata-mode capture legitimately strips authored text."""
    out: dict[str, dict] = {}
    ids = [a for a in assignment_ids if a]
    if not ids:
        return out
    for chunk in _chunks(ids):
        marks = _marks(len(chunk))
        for asg, at in conn.execute(MENU_PROGRESS_SQL % marks, chunk):
            out.setdefault(asg, {})["last_progress_at"] = at
        for asg, event, at, by, _q in conn.execute(MENU_NEWEST_SQL % marks, chunk):
            if event == "nudged":
                out.setdefault(asg, {})["nudged"] = {"by": by, "at": at}
        for asg, event, at, by, question in conn.execute(MENU_ANSWER_SQL % marks, chunk):
            if event == "escalated":
                out.setdefault(asg, {})["escalated"] = {
                    "question": question, "by": by, "at": at}
    return out


def fleet_open_rows(conn: sqlite3.Connection, fleet: str) -> list[dict]:
    """Every OPEN assignment the fleet's managers dispatched, oldest first —
    the `_OPEN_ROW_COLS` keys plus `expected_by`, `task_id` and the menu facts.
    Empty = the fleet has nothing open; a plane that cannot answer RAISES
    (`connect`), so the caller refuses instead of reporting a quiet fleet."""
    uid = fleet_uid(conn, fleet)
    # uid for the scope, then the 8 `_SIBLING_CLOSURE` binds — None throughout,
    # "everything landed": this reads the CURRENT open set, never an as-of one.
    rows = [dict(zip(FLEET_OPEN_COLS, r))
            for r in conn.execute(FLEET_OPEN_SQL, (uid,) + (None,) * 8)]
    facts = menu_facts(conn, [r["assignment_id"] for r in rows])
    for r in rows:
        # None for an id-less dispatch (a `sha:` ref, or none) — the row is
        # still the manager's to act on, and the caller names it by assignment.
        r["task_id"] = _task_id(r["source_ref"])
        f = facts.get(r["assignment_id"], {})
        r["last_progress_at"] = f.get("last_progress_at")
        r["escalated"] = f.get("escalated")
        r["nudged"] = f.get("nudged")
    return rows


def open_assignment_ids(conn: sqlite3.Connection, fleet: str, bot: str,
                        at: Optional[str] = None, *, entry: Optional[dict] = None
                        ) -> dict:
    """(dispatched_at epoch, task_id or None) → assignment_id for the bot's OPEN
    rows — the key `open_rows` returns its tuples under, so
    a caller can attach `menu_facts` to a row it already has WITHOUT a second
    definition of open and without guessing which assignment a repeated task id
    means (a re-dispatch under one id is legal; the pair separates them)."""
    out: dict = {}
    for occurred_at, source_ref, asg, _exp, _set in open_assignments(conn, fleet, bot, at, entry=entry):
        da = _epoch(occurred_at)
        if da is None:
            continue
        out[(da, _task_id(source_ref))] = asg
    return out


def open_rows_indexed(conn: sqlite3.Connection, fleet: str, bot: str, at: Optional[str] = None,
                      *, entry: Optional[dict] = None
                      ) -> tuple[list[tuple[int, Optional[int], Optional[str]]], dict]:
    """`open_rows` and `open_assignment_ids`, from ONE `open_assignments` read
    (chunk M-B fold, F7). `brief._dispatch_section` used to call both
    separately for the SAME (fleet, bot) — the shared matcher door's
    `open_dispatches` (itself `open_rows`) to get the row list, then
    `open_assignment_ids` again to key `menu_facts` — two round trips over
    the identical `OPEN_SQL` scan. This runs it once and derives both shapes
    from the same rows, provably the same values `open_rows` and
    `open_assignment_ids` would each return on their own: the index keeps
    EVERY row (id-less included, `_task_id` may be None), matching
    `open_assignment_ids`'s own no-filter; the row list leaves out the id-less
    rows `open_rows` leaves out. A row whose `occurred_at` does not parse
    is dropped from both, as it already was from each alone."""
    rows: list[tuple[int, Optional[int], Optional[str]]] = []
    index: dict = {}
    for occurred_at, source_ref, asg, expected_by, _set in open_assignments(conn, fleet, bot, at, entry=entry):
        da = _epoch(occurred_at)
        if da is None:
            continue
        tid = _task_id(source_ref)
        index[(da, tid)] = asg
        if tid is None:
            continue
        rows.append((da, _epoch(expected_by), tid))
    return rows, index
