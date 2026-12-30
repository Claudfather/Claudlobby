"""Worker utilization rollup — busy/idle % per bot over rolling windows.

The busy/idle series is the plane's ``bot.heartbeat`` samples (F18 closure
R2b: ``claudlobby.plane.utilization.heartbeat_series`` is the ONE reader,
shared with the plane's utilization read; keepalive.log is gone), joined with
the canonical Tasks of the last 7 days and the open ones. No new data
collection — pure aggregation of recorded samples.

Beside it stands who got the work (``claudlobby.work_shares``): what each bot
was given, how that ended and how long it had no open work.

`fleet utilization` and the status/Plane views recompute from the same reader.
No cached JSON registry or second writer is maintained.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .paths import Paths
from .task_work_queries import BotWork, CurrentWork, read_fleet_work
from .uptime import _MAX_INTERVAL_SECS, _fmt_duration
from .work_shares import LONGEST, WorkShare, work_shares

log = logging.getLogger("claudlobby.utilization")

_STALL_THRESHOLD_SECS = 7200


class PlaneUnreachable(RuntimeError):
    """The plane cannot answer (no db, unreadable, no schema): the rollup
    refuses rather than rendering every bot 0% busy — unreachable is not
    empty (#1216)."""


def fleet_heartbeat_series(conn, fleet: str, now: datetime, bot: str | None = None,
                           days: int = 7) -> dict[str, list[tuple[datetime, str]]]:
    """``{bot name (lower-cased): [(instant, state), ...]}`` for one fleet (or
    its one ``bot``) from the plane — the alias's tail is the bot's name,
    matched case-insensitively like every per-bot plane read (a case-variant
    alias mints a second identity; the series are merged in time order)."""
    from .plane.utilization import heartbeat_series      # lazy: that module imports the math from here
    out: dict[str, list[tuple[datetime, str]]] = {}
    for alias, entries in heartbeat_series(conn, now=now, fleet=fleet, days=days, bot=bot).items():
        out.setdefault(alias.rsplit("/", 1)[-1].lower(), []).extend(entries)
    for entries in out.values():
        entries.sort(key=lambda e: e[0])
    return out


def present_state_series(conn, fleet: str, now: datetime,
                         bot: str | None = None) -> dict[str, list[tuple[datetime, str]]]:
    """``fleet_heartbeat_series`` for a read that shows the present: what each bot
    does, since when, and its last 24 hours.

    It reads one day, and the seven days only of a bot whose state is older than
    that day. So of ``compute_bot_utilization``'s answer the ``_7d`` fields are
    not to be used: for them, read ``fleet_heartbeat_series``.
    """
    series = fleet_heartbeat_series(conn, fleet, now, bot, days=1)
    for name, entries in series.items():
        state = entries[-1][1]
        if state in ("BUSY", "IDLE") and _find_state_transition(entries, state) == entries[0][0]:
            # The week's place is looked for on its own: after wrong clocks it can lie behind the day's.
            series[name] = fleet_heartbeat_series(conn, fleet, now, name).get(name, entries)
    return series


@dataclass
class BotUtilization:
    """Per-bot utilization metrics."""

    name: str
    busy_pct_24h: float = 0.0
    busy_pct_7d: float = 0.0
    observed_secs_24h: float = 0.0
    observed_secs_7d: float = 0.0
    idle_since: datetime | None = None
    # Observed heartbeat BUSY streak, not assignment age.
    busy_age_secs: int | None = None
    current_task: str | None = None
    # Open assignments: more than one means current_task is the first of them (#2179).
    open_assignments: int | None = None
    state: str = "unknown"
    stall: bool = False
    work_assignments: tuple[CurrentWork, ...] = ()
    work_issues: tuple[dict, ...] = ()
    work_unavailable: str = ""
    #: Who got the work, by window ("24h", "7d").
    work: dict[str, WorkShare] = field(default_factory=dict)

    @property
    def work_unresolved(self) -> bool:
        return any(issue["blocking"] for issue in self.work_issues)


def _busy_durations(entries: list[tuple[datetime, str]], window: timedelta,
                    now: datetime) -> tuple[float, float]:
    """Observed BUSY/IDLE seconds; gaps are capped, UNKNOWN is unobserved."""
    cutoff = now - window
    windowed = [(ts, state) for ts, state in entries if ts >= cutoff]
    if not windowed:
        return 0.0, 0.0

    busy_secs = 0.0
    idle_secs = 0.0

    for i, (ts, state) in enumerate(windowed):
        if i + 1 < len(windowed):
            duration = (windowed[i + 1][0] - ts).total_seconds()
        else:
            duration = (now - ts).total_seconds()
        # cap a gap at 10 min of the preceding state (pinned legacy choice), and
        # CLAMP a negative duration to 0: a log never produced one, but a
        # time-skewed or out-of-order sample series can, and a negative
        # denominator renders as -50% / 300% (plane gauntlet, probed)
        duration = max(0.0, min(duration, _MAX_INTERVAL_SECS))

        if state == "BUSY":
            busy_secs += duration
        elif state == "IDLE":
            idle_secs += duration

    return busy_secs, idle_secs


def _busy_percentage(busy: float, idle: float) -> float:
    return round(100 * busy / (busy + idle), 1) if busy + idle else 0.0


def _compute_busy_pct(entries: list[tuple[datetime, str]], window: timedelta,
                      now: datetime) -> float:
    """Busy share of observed BUSY/IDLE time, excluding unobserved intervals."""
    return _busy_percentage(*_busy_durations(entries, window, now))


def _find_state_transition(
    entries: list[tuple[datetime, str]],
    target_state: str,
) -> datetime | None:
    """Find the start of the current run of ``target_state`` at the tail.

    Walks backward from the end of entries. If the last entry matches
    ``target_state``, keeps walking back while entries match. Returns
    the timestamp of the first entry in the contiguous run, or None if
    the last entry doesn't match ``target_state``. A gap longer than the
    cap above ends the run: nobody saw what the bot did in it.
    """
    if not entries:
        return None
    if entries[-1][1] != target_state:
        return None

    transition_ts = entries[-1][0]
    for ts, state in reversed(entries[:-1]):
        if state != target_state or (transition_ts - ts).total_seconds() > _MAX_INTERVAL_SECS:
            break
        transition_ts = ts
    return transition_ts


def compute_bot_utilization(
    bot_name: str,
    entries: list[tuple[datetime, str]],
    work: BotWork | None = None,
    now: datetime | None = None,
) -> BotUtilization:
    """Compute utilization for a single bot from its (instant, state) series
    (the plane's, via ``fleet_heartbeat_series``; empty = no sample recorded)."""
    if now is None:
        now = datetime.now(timezone.utc)

    entries = [
        (
            ts.astimezone(timezone.utc)
            if ts.tzinfo
            else ts.replace(tzinfo=timezone.utc),
            state,
        )
        for ts, state in entries
    ]

    today = _busy_durations(entries, timedelta(hours=24), now)
    week = _busy_durations(entries, timedelta(days=7), now)

    state = "unknown"
    if entries and (now - entries[-1][0]).total_seconds() <= _MAX_INTERVAL_SECS:
        state = {"BUSY": "working", "IDLE": "idle"}.get(entries[-1][1], "unknown")

    idle_since = None
    if state == "idle":
        idle_since = _find_state_transition(entries, "IDLE")

    busy_age_secs = None
    if state == "working":
        ts = _find_state_transition(entries, "BUSY")
        if ts:
            busy_age_secs = int((now - ts).total_seconds())

    stall = (
        busy_age_secs is not None
        and busy_age_secs > _STALL_THRESHOLD_SECS
    )

    return BotUtilization(
        name=bot_name,
        busy_pct_24h=_busy_percentage(*today),
        busy_pct_7d=_busy_percentage(*week),
        observed_secs_24h=sum(today),
        observed_secs_7d=sum(week),
        idle_since=idle_since,
        busy_age_secs=busy_age_secs,
        current_task=work.current_task if work else None,
        open_assignments=work.open_assignments if work else None,
        state=state,
        stall=stall,
        work_assignments=work.assignments if work else (),
        work_unavailable=work.unavailable if work else "",
    )


def compute_fleet_utilization(
    bots_dir: Path,
    paths: Paths,
    bot_names: list[str] | None = None,
    now: datetime | None = None,
    *,
    fleet: str | None = None,
    moments: list[datetime] | None = None,
) -> list[BotUtilization]:
    """Compute utilization for all bots (or a subset) in a fleet, from the
    plane. *fleet* names the plane's rows (default: the overlay's name); a
    plane that cannot answer raises ``PlaneUnreachable`` — never a rollup of
    zeros. *moments* gets the time of every sample of these bots, those that
    found no session too."""
    if now is None:
        now = datetime.now(timezone.utc)
    from .brief import plane_session
    plane, note = plane_session(paths, fleet=fleet)     # the ONE plane door (root mode resolves its fleet)
    if plane is None:
        raise PlaneUnreachable(note)
    if bot_names is None:
        bot_names = (
            sorted(d.name for d in bots_dir.iterdir() if d.is_dir() and (d / "bot.conf").is_file())
            if bots_dir.is_dir() else []
        )
    try:
        series = fleet_heartbeat_series(plane.conn, plane.fleet, now)
        if moments is not None:
            from .plane.utilization import down_moments      # lazy, as above
            names = {name.lower() for name in bot_names}
            moments.extend(at for name in names for at, _ in series.get(name, ()))
            moments.extend(at for alias, seen in down_moments(plane.conn, now=now, fleet=plane.fleet).items()
                           if alias.rsplit("/", 1)[-1].lower() in names for at in seen)
        work = read_fleet_work(plane.conn, fleet_uid=plane.pr.fleet_uid(plane.conn, plane.fleet),
                               fleet=plane.fleet, bot_names=bot_names, since=now - LONGEST)
        shares = work_shares(work, now)
    except Exception as exc:                          # a schema the reader cannot use: refuse
        raise PlaneUnreachable(f"the plane could not answer: {exc}") from exc
    finally:
        plane.close()

    results: list[BotUtilization] = []
    for name in bot_names:
        util = compute_bot_utilization(name, series.get(name.lower(), []),
                                       work.bots[name], now=now)
        util.work_issues = tuple(asdict(issue) for issue in work.issues)
        util.work = shares[name]
        results.append(util)

    return results


def format_utilization_summary(results: list[BotUtilization]) -> str:
    """One-line fleet summary for Telegram digest."""
    parts: list[str] = []
    for u in results:
        if u.state == "working" and u.busy_age_secs is not None:
            age = _fmt_duration(u.busy_age_secs)
            parts.append(f"{u.name} heads-down {age}")
        elif u.idle_since:
            idle_secs = (datetime.now(timezone.utc) - u.idle_since).total_seconds()
            parts.append(f"{u.name} idle {_fmt_duration(int(idle_secs))}")
        elif u.observed_secs_24h == 0:
            parts.append(f"{u.name} unknown")
        else:
            parts.append(f"{u.name} {int(u.busy_pct_24h)}% busy")
    return "team utilization: " + ", ".join(parts) if parts else "no bots"


def got_nothing(results: list[BotUtilization], manager: str | None, window: str = "7d") -> tuple[list[str], list[str]]:
    """The bots that got no task in *window*, without the manager, who hands the work out; and every bot the
    record can't answer for."""
    return ([u.name for u in results if u.name != manager and u.work[window].got == 0],
            [u.name for u in results if u.work[window].got is None])


def format_work_table(results: list[BotUtilization], manager: str | None) -> list[str]:
    """The last 7 days, one line per bot and at most 100 columns wide, then who got nothing."""
    width = min(24, max(3, *(len(u.name) for u in results))) if results else 3

    def row(name, *cells):
        name = name if len(name) <= width else name[:width - 1] + "…"
        return "  ".join([f"{name:<{width}}", *(f"{cell:>{size}}" for cell, size in zip(cells, (7, 12, 8, 9, 7, 7, 12)))])

    lines = ["The last 7 days, and OPEN as it is now (the last 24 hours: --json)",
             row("BOT", "GOT", "NO OPEN WORK", "FINISHED", "PASSED ON", "OPEN", "MEDIAN", "BUSY OF SEEN")]
    for u in results:
        share = u.work["7d"]
        busy = f"{u.busy_pct_7d:.0f}% of {u.observed_secs_7d / 3600:.0f}h" if u.observed_secs_7d else "unknown"
        if share.got is None:
            lines.append(row(u.name, *["unknown"] * 6, busy))
            continue
        lines.append(row(
            u.name, share.got, f"{share.secs_without_open_work / 3600:.0f}h of {share.secs_counted / 3600:.0f}h",
            share.finished, share.passed_on, u.open_assignments,
            "-" if share.median_secs_to_end is None else _fmt_duration(share.median_secs_to_end), busy))
    nothing, unknown = got_nothing(results, manager)
    others = [u for u in results if u.name != manager]
    left_out = len(others) < len(results)
    if nothing:
        lines.append(f"Got nothing in the last 7 days{', the manager not counted' if left_out else ''}: "
                     f"{', '.join(nothing)}.")
    elif others and all(u.work["7d"].got for u in others):
        lines.append(f"Every bot{' but the manager' if left_out else ''} got work in the last 7 days.")
    if unknown:
        lines.append(f"Unknown, the record could not answer: {', '.join(unknown)}.")
    own = [f"{u.name} {u.work['7d'].own}" for u in results if u.work["7d"].own]
    if own:
        lines.append(f"Tasks a bot gave itself are not in GOT: {', '.join(own)}.")
    return lines


# Public names for the ONE definition of busy/idle math, so the plane's
# heartbeat-series reader (claudlobby.plane.utilization) imports a stable
# contract rather than a private helper an unwitting rename could break.
compute_busy_pct = _compute_busy_pct
find_state_transition = _find_state_transition
