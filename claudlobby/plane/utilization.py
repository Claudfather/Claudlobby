"""Utilization over the plane — busy/idle % per bot from the recorded
``bot.heartbeat`` samples (Phase-6 surface). ONE definition of the math:
the legacy rollup's ``_compute_busy_pct`` (``claudlobby.utilization``,
which reads keepalive JSONL) is reused verbatim over the plane's series —
busy % = BUSY seconds / (BUSY + IDLE seconds), downtime gaps and UNKNOWN
excluded — so the two surfaces can never disagree on what "busy" means.
Durations come from consecutive samples' ``occurred_at`` (the emitter's
tick instant) in TIME order — never ingest order, which a re-ingested
spool can invert (probed: 300% busy). A sample stamped in the future
(RTC skew) is dropped as a clock error, not data (probed: -50% busy). A
downtime gap credits at most 10 minutes of the preceding state — the
legacy definition's pinned choice, inherited rather than re-decided. A
single sample's state extends to `now` (the legacy semantic), so a bot
with one fresh BUSY sample reads 100% and one IDLE sample 0% — one
minute of evidence, honestly one minute of evidence; `samples` is on the
row so a reader can weigh it.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from ..utilization import compute_busy_pct, find_state_transition
from .queries import fleet_alias_range
from .time import first_row_since, instant_key, register_instant_key

# Fleet scope is applied IN SQL (an alias range) — the lens measured
# 730 ms at 21 bots × 7 d when every fleet's rows were fetched and parsed
# before Python discarded the other fleets'. The CROSS JOIN pins SQLite's
# join order: scope the small identity_registry first, then search each kept
# identity's heartbeats on idx_samples_subject (subject_uid, metric, ...).
# Left to the planner it drove from metric_samples and walked the host's
# whole sample history before the fleet filter (measured: >15 s on a
# ~650MB plane).
HEARTBEAT_SERIES_SQL = (
    "SELECT i.alias AS alias, m.occurred_at AS occurred_at, m.value AS value"
    " FROM identity_registry i CROSS JOIN metric_samples m"
    "  ON m.subject_uid = i.uid AND m.metric = 'bot.heartbeat'"
    # Where the window can begin in the record (first_row_since): the index ends
    # with this number and has no time in it, so without a first number each
    # bot's samples are all read, back to the oldest one kept.
    "  AND m.ingest_seq >= ?"
    # The text bound only narrows the rows the instant key reads: it sits a day
    # below the window in UTC, and ingest writes every occurred_at as an aware
    # isoformat, whose offset is under a day. The instant key alone decides the
    # window (#1599).
    " WHERE m.occurred_at >= ? AND claudlobby_instant_key(m.occurred_at) >= ?"
    f" AND (? IS NULL OR {fleet_alias_range('i.alias')})"
    # optional one bot: the alias's tail after its last '/', case-folded
    # (substr, not LIKE, so a '_' in a name is literal)
    " AND (? IS NULL OR lower(substr(i.alias, length(i.alias) - length(?)))"
    "  = '/' || lower(?))"
    # Ingest order here: heartbeat_series sorts each bot's samples by instant,
    # a stable sort, so samples at one instant keep it.
    " ORDER BY i.alias, m.ingest_seq"
)
# The samples that found a bot's session gone.
SESSION_DOWN_SQL = HEARTBEAT_SERIES_SQL.replace("'bot.heartbeat'", "'bot.session_up'")


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _samples(conn, sql: str, now: datetime, fleet: str | None, days: int, bot: str | None = None) -> list:
    """The (alias, occurred_at, value) rows of the last *days*."""
    register_instant_key(conn)
    start = now - timedelta(days=days)
    since = instant_key(start.isoformat())
    if since is None:
        raise ValueError("heartbeat now must be a timezone-aware instant")
    floor = (start - timedelta(days=1)).astimezone(timezone.utc).isoformat()
    # Fetched whole before parsing: over the live cursor, the snapshot would be
    # held while every one of tens of thousands of rows is parsed (#1905).
    return conn.execute(sql, (first_row_since(conn, start), floor, since,
                              fleet, fleet, fleet, bot, bot, bot)).fetchall()


def down_moments(conn, *, now: datetime, fleet: str, days: int = 7) -> dict[str, list[datetime]]:
    """``{alias: [instant, ...]}``: when keepalive looked and found no session.
    Such a sample has no state, so ``heartbeat_series`` does not have it."""
    out: dict[str, list[datetime]] = {}
    for alias, occ, _ in _samples(conn, SESSION_DOWN_SQL, now, fleet, days):
        ts = _parse(occ)
        if ts is not None:
            out.setdefault(alias, []).append(ts)
    return out


def heartbeat_series(conn, *, now: datetime | None = None,
                     fleet: str | None = None, days: int = 7,
                     bot: str | None = None) -> dict[str, list[tuple[datetime, str]]]:
    """``{alias: [(instant, BUSY|IDLE|UNKNOWN), ...]}`` in TIME order — the
    recorded (instant, verdict) pairs EVERY keepalive-derived read consumes
    (this surface, ``claudlobby.utilization``, ``claudlobby status``; F18
    closure R2b: the keepalive.log those once parsed is gone). ONE reader,
    so no two surfaces can disagree about what was recorded."""
    if now is None:
        now = datetime.now(timezone.utc)
    series: dict[str, list] = {}
    for alias, occ, raw in _samples(conn, HEARTBEAT_SERIES_SQL, now, fleet, days, bot):
        ts = _parse(occ)
        try:
            state = (json.loads(raw) if isinstance(raw, str) else raw or {}).get("state")
        except (ValueError, AttributeError):
            state = None
        if ts is None or not isinstance(state, str):
            continue                      # an unreadable sample is skipped, not counted
        if ts > now + timedelta(seconds=60):
            continue                      # a future stamp is a clock error, not data
        series.setdefault(alias, []).append((ts, state))
    for entries in series.values():
        entries.sort(key=lambda entry: entry[0])   # by instant; stable, so ties keep ingest order
    return series


def bot_utilization(conn, *, now: datetime | None = None,
                    fleet: str | None = None, days: int = 7) -> list[dict]:
    if now is None:
        now = datetime.now(timezone.utc)
    series = heartbeat_series(conn, now=now, fleet=fleet, days=days)
    out = []
    for alias in sorted(series):
        entries = series[alias]
        # idle_since = the FIRST IDLE of the current idle run — the legacy
        # definition (find_state_transition), not "last BUSY": one definition
        idle_since = find_state_transition(entries, "IDLE") if entries[-1][1] == "IDLE" else None
        out.append({
            "alias": alias, "short": alias.rsplit("/", 1)[-1],
            "samples": len(entries),
            "busy_pct_24h": round(compute_busy_pct(entries, timedelta(days=1), now), 1),
            "busy_pct_7d": round(compute_busy_pct(entries, timedelta(days=7), now), 1),
            "last_state": entries[-1][1],
            "idle_since": idle_since.isoformat() if idle_since else None,
        })
    return out
