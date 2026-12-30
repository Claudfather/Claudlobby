"""One team's recap: the tasks that ended since a moment, and those that are blocked or open now."""

from __future__ import annotations

import sqlite3

from .finished_tasks import words_of
from .plane.time import instant_key
from .review_queries import task_report_pr_urls
from .task_state import read_tasks

#: The most tasks a section shows. The totals count them all.
SHOWN = 20
_ENDED = {"completed": "finished", "failed": "failed", "cancelled": "withdrawn"}
SECTIONS = ("finished", "blocked", "failed", "withdrawn", "open")


def _handed_on(task) -> str | None:
    """When the task was last handed from one holder to the next, or None."""
    moved = [a.terminal_event.occurred_at for a in task.assignments
             if a.terminal_event is not None and a.terminal_event.event == "reassigned"]
    return max(moved, key=instant_key, default=None)


def _row(task, names: dict) -> dict:
    """One task's facts, with None for what does not apply to it."""
    held, end = task.current_assignment, task.terminal_event
    if held is None and end is not None:  # an ended task's holder is its last assignment's
        held = task.assignments[-1] if task.assignments else None
    row = dict.fromkeys(("ended_at", "holder", "summary", "blocked_since", "blocked_reason", "expired_at",
                         "handed_on_at"))
    row.update(task_id=task.task_id, title=task.title, state=task.state,
               admitted_at=next((event.occurred_at for event in task.history), None), pr_urls=[])
    if held is not None:
        row["holder"] = names.get(held.assignee_uid, held.assignee_uid)
    if end is not None:
        row["ended_at"], row["summary"] = end.occurred_at, words_of(end)[0]
        return row
    row["handed_on_at"] = _handed_on(task)
    if task.current_assignment is None and task.assignments:
        last = task.assignments[-1].terminal_event
        if last is not None and last.event == "expired":
            row["expired_at"] = last.occurred_at
    if task.state == "blocked":
        waits = [event for event in task.history if event.event == "blocked_waiting"]
        if waits:
            row["blocked_since"], row["blocked_reason"] = waits[-1].occurred_at, words_of(waits[-1])[0]
    return row


def recap(conn: sqlite3.Connection, *, fleet_uid: str, since: str, names: dict) -> dict:
    """The five sections and their totals. ``since`` is an ``instant_key``; an ending counts by the time it was
    recorded with. Ends come newest first, open and blocked tasks oldest first. The caller owns the snapshot."""
    sections: dict[str, list] = {name: [] for name in SECTIONS}
    for task in read_tasks(conn, fleet_uid=fleet_uid).tasks:
        end = task.terminal_event
        if end is not None:
            at = instant_key(end.occurred_at)
            if end.event in _ENDED and at is not None and at >= since:
                sections[_ENDED[end.event]].append((at, task))
        elif task.open:
            name = "blocked" if task.state == "blocked" else "open"
            admitted = next((instant_key(event.occurred_at) for event in task.history), None)
            sections[name].append((admitted or "", task))
    totals = {name: len(rows) for name, rows in sections.items()}
    out: dict = {"totals": totals}
    for name, rows in sections.items():
        rows.sort(key=lambda row: (row[0], row[1].task_id), reverse=name in _ENDED.values())
        out[name] = [_row(task, names) for _, task in rows[:SHOWN]]
    for row in out["finished"]:
        row["pr_urls"] = task_report_pr_urls(conn, row["task_id"], fleet_uid)
    return out
