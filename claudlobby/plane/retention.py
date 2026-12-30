"""Retention: metric samples and old system events (spec §F20/§10 mutation surface).

Raw ``metric_samples`` are the 30-day incident-join window, and past it they
age out. The ruling's hard edges, enforced here:

  - **Family-scoped, and there are TWO lanes (#1659).** One DELETEs
    ``metric_samples``. The second DELETEs a NAMED, ALLOWLISTED
    set of ``system`` events and nothing else — see
    :data:`PRUNABLE_SYSTEM_EVENTS`. Deletion for retention is not
    mutation of history (spec §10).

    **The "and NOTHING else" this docstring used to claim was load-bearing
    for code outside this module**, which is why the second lane is an
    allowlist rather than an age sweep. ``claudlobby/_runtime_scripts/selfstart-snapshot.sh``
    reads ``fleet_rescue`` receipts from the plane and its boot gate fails
    CLOSED on an UNREACHABLE read (exit 7, "a receipt gate that fails OPEN
    is the one failure this measurement must never have") — but a receipt
    that was PRUNED is not unreachable, it is absent, and absent is read as
    a certain no-receipt. A second deletion lane could therefore silently
    credit a rescued boot as a self-start without touching that gate at
    all. ``boot-capture`` records land as system events for the same stated
    reason.
  - **The ledger is NEVER touched.** ``ingest_ledger`` is the ordering
    authority AND the event_id dedupe horizon — its rows outlive every
    family row, so the dedupe window is the ledger's lifetime. A
    retention pass that deleted a ledger row would shrink that horizon
    and let a replayed old event re-ingest as new.
  - **Aged by ``ingested_at``, the ledger's landing clock — never
    ``occurred_at``.** occurred_at is the carrier's instant and skews
    freely on the RTC-less Pi; ingested_at is when the row entered the db,
    which is FORWARD-MOVING during normal operation. So a backfilled
    sample with an ancient occurred_at is kept 30 days from ingestion
    (correct: it is in the join window from when we learned it), and the
    conservative direction holds — because the failure mode of
    over-deleting is silent data loss. The one exposure (gauntlet-probed):
    ingested_at is `now()`, NOT strictly monotonic, so a >30-day BACKWARD
    clock step at boot (this host's stale-RTC class) can stamp a fresh row
    with an old ingested_at that a later corrected-clock prune deletes. A
    routine minutes-scale skew is safe (deletes 0), only a gross error
    bites, and a lost heartbeat re-emits next tick — so the sample lane
    tolerates it; a durable family would need a monotonic cutoff.

This module is the pure logic; the daemon does NOT run it (INGEST ONLY by
scope tripwire) — a separate CLI door (``claudlobby plane prune``) invoked
by a composed timer owns it, writing through its own connection (WAL lets
it delete while the daemon ingests). No VACUUM: it would lock the db
against the live daemon, and SQLite reuses freed pages, so the file
plateaus rather than growing — disclosed, not reclaimed.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic

from .time import first_ledger_row

DEFAULT_RETENTION_DAYS = 30


@dataclass
class RetentionResult:
    cutoff: str            # ISO — rows with ingested_at < this age out
    candidates: int        # metric_samples older than the cutoff
    deleted: int           # rows actually removed (0 on dry-run)
    dry_run: bool


#: THE ONLY system event types this lane may delete (#1659).
#:
#: **An allowlist, and the direction IS the safety property.** Forgetting to
#: list a type here means it is KEPT; a denylist of protected types would mean
#: a forgotten type is DELETED. The first failure costs disk, the second costs
#: a boot-integrity gate — see the module docstring on `fleet_rescue`. So this
#: set names what may go, and the complement is everything else, proved by
#: construction rather than by enumerating what was checked.
#:
#: **No door decides anything by them.** They are shown where every event is
#: shown (`event list`, `event show`, `plane-lookup.py --events`) and counted
#: by two reads of the local page; `fleet-pulse.sh` reads the
#: `data/.last-tool-call` FILE's mtime, not a plane row. That is the
#: discriminator between a sample-like event and one that IS the record:
#: whether a door acts on it.
#:
#: **And they are 98% of the volume**, measured on the one complete day this
#: host's post-cutover record holds (2026-09-21): 12,963 `tool_call` and 2,163
#: `wip_uncommitted` out of 15,422 system events that day. Keeping the set
#: minimal therefore costs ~2% of the win and removes most of the risk.
PRUNABLE_SYSTEM_EVENTS = frozenset({
    "tool_call",        # one per guarded hook invocation (claudlobby/_runtime_scripts/bot-vitals.sh)
    "wip_uncommitted",  # one per dirty repo per fleet-pulse tick
})


#: How the lane of system events deletes: this many rows a statement, and as many
#: statements a step as fit into this much write lock. A read, which locks
#: nobody out, looks at this many rows.
_GROUP = 100
_LOCK_S = 0.2
_LOOK = 5000

#: The row of `prune_watermarks` in which that lane notes how far it is done, as
#: a place in the ledger. No event has this family, so it explains no absence.
_DONE = "system-events-done"

_IN_LANE = f"kind = 'system' AND event IN ({','.join('?' for _ in PRUNABLE_SYSTEM_EVENTS)})"


def pruned_before(conn, family: str = "system") -> str | None:
    """The cutoff behind which rows of this family are gone; None when none ever went."""
    row = conn.execute("SELECT pruned_before FROM prune_watermarks WHERE family = ?", (family,)).fetchone()
    return row[0] if row else None


def _done(conn) -> int | None:
    place = pruned_before(conn, _DONE)
    return int(place) if place else None


def first_pass_complete(conn) -> bool:
    """Whether the lane has been through the whole record once."""
    return _done(conn) is not None


def newest_row(conn) -> str:
    """When the ledger's last row was written; "" when it has none."""
    row = conn.execute("SELECT ingested_at FROM ingest_ledger ORDER BY ingest_seq DESC LIMIT 1").fetchone()
    return row[0] if row else ""


def _places(conn, cutoff: str, through: int | None) -> tuple[int, int]:
    """Where in the ledger a pass begins, and the first row behind it.

    The first pass looks at every row, up to the last one that a saved copy
    holds. It trusts no order of dates: behind a row from a clock that ran
    ahead, old ones would count as young, and go later without a copy."""
    done = _done(conn)
    if done is None:
        stop = conn.execute("SELECT COALESCE(MAX(ingest_seq), 0) + 1 FROM ingest_ledger").fetchone()[0]
    else:
        stop = first_ledger_row(conn, lambda written: written >= cutoff)
    return done or 1, stop if through is None else min(stop, through + 1)


def old_system_rows(conn, *, now, days: int = DEFAULT_RETENTION_DAYS,
                    through: int | None = None, most: int = -1) -> int:
    """How many rows the next pass would delete, counted up to `most` (-1: all of them)."""
    cutoff = _cutoff_iso(now, days)
    return conn.execute(
        f"SELECT COUNT(*) FROM (SELECT 1 FROM events WHERE {_IN_LANE} AND ingest_seq >= ?"
        " AND ingest_seq < ? AND ingested_at < ? LIMIT ?)",
        (*PRUNABLE_SYSTEM_EVENTS, *_places(conn, cutoff, through), cutoff, most)).fetchone()[0]


def prune_system_events(conn, *, now=None, days: int = DEFAULT_RETENTION_DAYS, through: int | None = None,
                        backlog: int = DEFAULT_RETENTION_DAYS) -> Iterator[int]:
    """Age out the allowlisted system events in small steps; yields the rows each one deleted.

    Same two hard edges as the sample lane and for the same reasons: the
    ``ingest_ledger`` is NEVER touched (it is the dedupe horizon, and shrinking
    it would let a replayed old event re-ingest as new), and rows age by
    ``ingested_at`` rather than ``occurred_at``. A caller cannot widen the
    lane: the allowlist is the contract, not a default.

    Because the ledger is untouched, this reclaims the event rows and not their
    ledger rows — so it bounds the family that grows fastest without changing
    the dedupe window. That is a deliberate half-measure: the alternative
    trades a disk bound for a correctness hazard.

    A step is one short transaction with its own watermark. Between two steps
    nothing is locked or half done, so the caller may pause there, or stop for
    good: the next pass goes on. One that runs to its end notes where, and the
    next begins there instead of walking through everything that is kept.

    ``through``: the last ledger row that a saved copy holds. No row behind it
    goes, and with 0 none does: such a pass only notes that there was no backlog.
    ``backlog``: what is older than this many days has to be gone before a first
    pass counts. One with a wider window sees less of it, so it notes its end
    only when it leaves no row of the lane behind.
    """
    at = now or datetime.now(timezone.utc)
    cutoff = _cutoff_iso(at, days)
    counts = days <= backlog or first_pass_complete(conn)
    place, stop = _places(conn, cutoff, through)
    done = max(place, stop)
    while rows := conn.execute(
            f"SELECT ingest_seq, ingested_at FROM events WHERE {_IN_LANE} AND ingest_seq >= ?"
            " AND ingest_seq < ? ORDER BY ingest_seq LIMIT ?",
            (*PRUNABLE_SYSTEM_EVENTS, place, stop, _LOOK)).fetchall():
        place = rows[-1][0] + 1
        # A row from a clock that ran ahead is not old yet: the next pass begins with it.
        done = min([done, *(seq for seq, date in rows if date >= cutoff)])
        old = [seq for seq, date in rows if date < cutoff]
        while old:
            deleted = 0
            conn.execute("BEGIN IMMEDIATE")
            try:
                until = monotonic() + _LOCK_S
                while True:
                    group, old = old[:_GROUP], old[_GROUP:]
                    deleted += conn.execute(
                        f"DELETE FROM events WHERE ingest_seq IN ({','.join('?' * len(group))})"
                        f" AND {_IN_LANE} AND ingested_at < ?",
                        (*group, *PRUNABLE_SYSTEM_EVENTS, cutoff)).rowcount
                    if not old or monotonic() >= until:
                        break
                _record_prune(conn, "system", cutoff, at)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            yield deleted
    if counts or done == stop:
        conn.execute("INSERT OR REPLACE INTO prune_watermarks (family, pruned_before, pruned_at) VALUES (?, ?, ?)",
                     (_DONE, str(done), at.isoformat()))
        conn.commit()


def _record_prune(conn, family: str, cutoff: str, at: datetime) -> None:
    """RECORD THE PRUNE so the duplicate verifier can tell a pruned row from a
    corrupted one (#1659 review). Without this, replaying a pruned event
    reaches `_verify_duplicates` with a ledger row and no family row and is
    refused as integrity damage -- taking every other event in that batch
    with it.

    A WATERMARK, not a row per pruned event: the latter would store as much
    as the prune deleted. The cost is a real and bounded loss of coverage,
    stated rather than hidden: for a row of the family older than the watermark,
    a genuinely absent family row now classifies as pruned rather than
    corrupt. That is strictly tighter than teaching the verifier to accept
    any absent family row for a prunable type, which would hold forever and
    for new rows too; here it holds only behind a cutoff a lane actually
    ran, and only for the family it ran on.

    `MAX` so a re-run with a longer window cannot walk the watermark
    backwards and re-expose rows it already explained."""
    conn.execute(
        "INSERT INTO prune_watermarks (family, pruned_before, pruned_at)"
        " VALUES (?, ?, ?)"
        " ON CONFLICT(family) DO UPDATE SET"
        "   pruned_before = MAX(pruned_before, excluded.pruned_before),"
        "   pruned_at = excluded.pruned_at",
        (family, cutoff, at.isoformat()),
    )


def _cutoff_iso(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).isoformat()


def prune_metric_samples(conn, *, now=None, days: int = DEFAULT_RETENTION_DAYS,
                         dry_run: bool = False) -> RetentionResult:
    """Age out metric_samples older than ``days`` by ingested_at.

    conn: a WRITE connection to the plane db. ``now`` is injected (defaults
    to real UTC) so the whole thing is deterministic under test. Returns
    the count acted on; a dry run reports candidates without deleting.

    Only the rows before the place that first_ledger_row finds are looked at.
    While the recorded times grow, that is the first row that is young enough.
    Where a clock was wrong, an old row can lie behind that place. It waits for
    a later run, at the latest for one that finds every row before it old too.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if days < 0:
        raise ValueError("retention days cannot be negative")
    cutoff = _cutoff_iso(now, days)

    stop = first_ledger_row(conn, lambda written: written >= cutoff)
    candidates = conn.execute(
        "SELECT COUNT(*) FROM metric_samples WHERE ingest_seq < ? AND ingested_at < ?",
        (stop, cutoff)).fetchone()[0]
    if dry_run or candidates == 0:
        return RetentionResult(cutoff=cutoff, candidates=candidates,
                               deleted=0, dry_run=dry_run)

    # The DELETE names metric_samples explicitly and by nothing else — the
    # ledger (and every other family) is untouched by construction.
    cur = conn.execute(
        "DELETE FROM metric_samples WHERE ingest_seq < ? AND ingested_at < ?", (stop, cutoff))
    deleted = cur.rowcount

    if deleted:
        _record_prune(conn, "metric_sample", cutoff, now)
    return RetentionResult(cutoff=cutoff, candidates=candidates,
                           deleted=deleted, dry_run=False)
