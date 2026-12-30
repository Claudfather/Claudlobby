"""Read-only view of the per-fleet workstream registry — the Plane's rendering.

Since the F18 closure the registry is materialized from the plane's workstream
events (``claudlobby/_runtime_scripts/plane-readers.py::workstream_registry``); there is no file.
Mutations use the canonical workstream operation owner.
"""

from __future__ import annotations

import os
from datetime import datetime

from .paths import Paths
from .plain_words import visible

#: The longest title that the list shows, in characters.
LIST_TITLE = 60


def lease_days_env() -> int:
    """The lease window the registry is rendered with (``WORKSTREAM_LEASE_DAYS``,
    default 14) — one definition for every reader."""
    try:
        return int(os.environ.get("WORKSTREAM_LEASE_DAYS") or 14)
    except ValueError:
        return 14


def plane_workstreams(paths: Paths, plane=None, *, lease_days: int | None = None, tasks=None):
    """(entries, None) — the ``{id: entry}`` map from the plane — or (None, note)
    when the plane cannot answer: unreachable, no stdlib readers, no fleet, or a
    fleet the plane holds no bot of. Never an empty map for a plane that could
    not be read (the caller omits with the note, or refuses). *plane* is a
    caller's open session (``brief.plane_session``); else one is opened here.
    *tasks* is the fleet's reducer read the caller already holds in that
    session's snapshot; None lets the registry read its own."""
    from .brief import plane_session
    session, note = (plane, None) if plane is not None else plane_session(paths)
    if session is None:
        return None, note
    try:
        reg = session.pr.workstream_registry(session.conn, session.fleet,
                                             lease_days=lease_days if lease_days is not None else lease_days_env(),
                                             tasks=tasks)
    except Exception as exc:
        return None, f"the plane cannot answer: {exc}"
    finally:
        if plane is None:
            session.close()
    return reg.get("workstreams", {}), None


def _day(ts: str | None) -> str:
    """ISO timestamp -> YYYY-MM-DD for compact columns; empty on None."""
    return (ts or "")[:10]


def blocked_waits(workstreams: dict, now: int) -> list[dict]:
    """Current declared waits; old blocked rows keep an unknown addressee."""
    rows = []
    for row in workstreams.values():
        if row.get("status") != "blocked":
            continue
        at = row.get("blocked_at")
        try:
            age = max(0, now - int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp())) if at else None
        except (ValueError, AttributeError):
            age = None
        rows.append({"id": row.get("id"), "title": row.get("title"),
                     "owner_bot": row.get("owner_bot"), "blocked_at": at,
                     "age_seconds": age, "note": row.get("blocked_note"),
                     "waiting_on": row.get("waiting_on"),
                     "wait_kind": "declared" if row.get("waiting_on") else "unknown_addressee"})
    return sorted(rows, key=lambda item: (item["blocked_at"] or "", item["id"] or ""))


def format_list(workstreams: dict) -> str:
    if not workstreams:
        return "No workstreams."
    # active first, then by open date — the portfolio the manager scans.
    order = {"active": 0, "blocked": 1, "done": 2, "abandoned": 3}
    rows = sorted(
        workstreams.values(),
        key=lambda w: (order.get(w.get("status", ""), 9), w.get("opened_ts", "")),
    )
    from .finished_tasks import shortened

    header = f"{'ID':<35} {'STATUS':<9} {'OWNER':<10} {'LEASE':<10} {'TITLE':<{LIST_TITLE}} NEXT"
    lines = [header, "-" * len(header)]
    for w in rows:
        lines.append(
            f"{w.get('id', ''):<35} {w.get('status', ''):<9} "
            f"{(w.get('owner_bot') or '—'):<10} {_day(w.get('lease_expires_ts')):<10} "
            f"{shortened(visible(w.get('title')), LIST_TITLE):<{LIST_TITLE}} {w.get('next') or ''}"
        )
    return "\n".join(map(visible, lines))


def format_show(w: dict, found: dict) -> str:
    """The workstream *w* with its tasks, as ``goal_tasks.read_goal`` *found* them: what waits for a person first."""
    from .goal_tasks import goal_lines, left_out_line

    lines = [f"{w.get('id', '')} — {w.get('title', '')}"]
    if w.get("status") == "blocked" and (w.get("waiting_on") or "").startswith("human:"):
        lines.append(f"the goal waits for {w['waiting_on']}: {w.get('blocked_note') or '(its note is not on record)'}")
    lines += [
        *goal_lines(found, w.get("fleet") or ""),
        f"  status:   {w.get('status', '')}",
        f"  fleet:    {w.get('fleet') or '—'}",
        f"  project:  {w.get('project') or '—'}",
        f"  owner:    {w.get('owner_bot') or '—'}",
        f"  next:     {w.get('next') or '—'}",
        f"  opened:   {w.get('opened_ts', '')}",
        f"  progress: {w.get('last_progress_ts', '')}",
        f"  lease:    {w.get('lease_expires_ts', '')}",
    ]
    if w.get("status") == "blocked":
        lines.extend((f"  waiting on: {w.get('waiting_on') or 'unknown'}",
                      f"  block note: {w.get('blocked_note') or '—'}",
                      f"  blocked at: {w.get('blocked_at') or 'unknown'}"))
    if w.get("closed_ts"):
        closer = f" by {w['closed_by']}" if w.get("closed_by") else ""
        lines.append(f"  closed:   {w['closed_ts']}{closer}")
    refs = w.get("refs") or {}
    if refs.get("issues") or refs.get("prs"):
        lines.append(
            f"  refs:     issues={refs.get('issues') or []} prs={refs.get('prs') or []}"
        )
    renewals = w.get("renewals") or []
    if renewals:
        lines.append(
            f"  renewals: {len(renewals)} (last: {renewals[-1].get('note', '')})"
        )
    return "\n".join(map(visible, lines + left_out_line(found, w.get("id", ""))))
