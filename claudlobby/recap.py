"""One team's recap: the tasks that ended since a moment, and those that are blocked or open now."""

from __future__ import annotations

import sqlite3

from .finished_tasks import words_of
from .plain_words import visible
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


def _row(task, names: dict, said: dict) -> dict:
    """One task's facts, with None for what does not apply to it. *said* gets the event whose words a line shows."""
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
        row["ended_at"], row["summary"], said[task.task_id] = end.occurred_at, words_of(end)[0], end
        return row
    row["handed_on_at"] = _handed_on(task)
    if task.current_assignment is None and task.assignments:
        last = task.assignments[-1].terminal_event
        if last is not None and last.event == "expired":
            row["expired_at"] = last.occurred_at
    if task.state == "blocked":
        waits = [event for event in task.history if event.event == "blocked_waiting"]
        if waits:
            said[task.task_id] = waits[-1]
            row["blocked_since"], row["blocked_reason"] = waits[-1].occurred_at, words_of(waits[-1])[0]
    return row


def recap(conn: sqlite3.Connection, *, fleet_uid: str, since: str, names_of) -> tuple[dict, dict]:
    """The five sections and their totals. ``since`` is an ``instant_key``; an ending counts by the time it was
    recorded with. Ends come newest first, open and blocked tasks oldest first. ``names_of`` gives the names of the
    holders' uids. Also returns, by task ID, the event whose words a line shows. The caller owns the snapshot."""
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
    names = names_of({a.assignee_uid for rows in sections.values() for _, task in rows[:SHOWN] for a in task.assignments})
    said: dict = {}
    for name, rows in sections.items():
        out[name] = [_row(task, names, said) for _, task in rows[:SHOWN]]
    for row in out["finished"]:
        row["pr_urls"] = task_report_pr_urls(conn, row["task_id"], fleet_uid)
    return out, said


def _flat(text: str) -> str:
    return visible(" ".join(text.split()))


def lines(data: dict, said: dict, *, clock, one_line) -> tuple[str, ...]:
    """What a person reads: every recorded text on one line, with its control characters written out."""
    totals, since = data["totals"], clock(data["since"])
    head = f"recap of {_flat(data['fleet'])} since {since}"
    starts = data["record_starts"]
    begins = ((f"the record begins {clock(starts)}: nothing before that is here",)
              if starts is not None and starts > data["since"] else ())
    if not any(totals.values()):
        return (f"{head}: nothing finished, failed or withdrawn, and nothing open.", *begins)

    def words(row) -> str:
        return one_line(said[row["task_id"]]) if row["task_id"] in said else ""

    def who(row) -> str:
        if row["holder"] is not None:
            moved = "" if row["handed_on_at"] is None else f" (handed on {clock(row['handed_on_at'])})"
            return _flat(row["holder"]) + moved
        if row["expired_at"] is not None:
            return f"nobody (its assignment expired {clock(row['expired_at'])})"
        return "nobody"

    def heading(name: str, total: int, shown: int, which: str, command: str) -> str:
        return f"{name} ({total})" if total <= shown else f"{name} ({total}, {which} {shown}; all: {command})"

    out = [head, *begins, heading("finished", totals["finished"], len(data["finished"]), "newest",
                                  f"task list --state completed --since {data['since']}")]
    for row in data["finished"]:
        pulls = " ".join(map(_flat, row["pr_urls"])) or "no pull request on record"
        out.append(f"  {clock(row['ended_at'])}  {_flat(row['title'])}  {pulls}")
    stopped = sum(totals[name] for name in ("blocked", "failed", "withdrawn"))
    if stopped:
        rows = data["blocked"] + data["failed"] + data["withdrawn"]
        out.append(heading("blocked, failed or withdrawn", stopped, len(rows), "showing", "task list --state all"))
        for row in data["blocked"]:
            since_when = "" if row["blocked_since"] is None else f" since {clock(row['blocked_since'])}"
            out.append(f"  blocked{since_when}  {_flat(row['title'])}  {who(row)}: {words(row)}")
        for name in ("failed", "withdrawn"):
            out += [f"  {name} {clock(row['ended_at'])}  {_flat(row['title'])}  {words(row)}" for row in data[name]]
    if totals["open"]:
        out.append(heading("open", totals["open"], len(data["open"]), "oldest", "task list"))
        for row in data["open"]:
            admitted = "" if row["admitted_at"] is None else f"since {clock(row['admitted_at'])}  "
            out.append(f"  {admitted}{_flat(row['title'])}  {who(row)}")
    else:
        out.append("open (0)")
    return tuple(out)
