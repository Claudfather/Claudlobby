"""One team's recap: the tasks that ended since a moment, and those that are blocked or open now."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

from .finished_tasks import SUMMARY, TITLE, shortened, words_of
from .plain_words import visible
from .plane.time import instant_key
from .review_queries import task_report_pr_urls
from .task_state import read_tasks

#: The most tasks a section shows. The totals count them all.
SHOWN = 20
_ENDED = {"completed": "finished", "failed": "failed", "cancelled": "withdrawn"}
SECTIONS = ("finished", "blocked", "failed", "withdrawn", "open")
#: A cell longer than this is not padded to, so that one long title does not push its column out.
_COLUMN = 48


def _handed_on(task) -> str | None:
    """When the task was last handed from one holder to the next, or None."""
    moved = [a.terminal_event.occurred_at for a in task.assignments
             if a.terminal_event is not None and a.terminal_event.event == "reassigned"]
    return max(moved, key=instant_key, default=None)


def _blocks_since_it_went_on(task) -> list:
    """The blocks of a blocked task since it last went on, in the order of the record. It goes on when its holder
    accepts it, reports progress or resumes it; a new holder's events are a list of their own."""
    blocks: list = []
    for event in task.current_assignment.history if task.current_assignment else ():
        if event.event == "blocked_waiting":
            blocks.append(event)
        elif event.event in ("accepted", "progress", "resumed"):
            blocks = []
    return blocks


def _row(task, names: dict, said: dict) -> dict:
    """One task's facts, with None for what does not apply to it. *said* gets the event whose words a line shows."""
    held, end = task.current_assignment, task.terminal_event
    if held is None and end is not None:  # an ended task's holder is its last assignment's
        held = task.assignments[-1] if task.assignments else None
    row = dict.fromkeys(("ended_at", "holder", "summary", "blocked_since", "blocked_reason", "expired_at",
                         "handed_on_at"))
    row.update(task_id=task.task_id, title=shortened(task.title, TITLE), state=task.state,
               admitted_at=task.occurred_at, pr_urls=[])
    if held is not None:
        row["holder"] = names.get(held.assignee_uid, held.assignee_uid)
    if end is not None:
        row["ended_at"], row["summary"] = end.occurred_at, shortened(words_of(end)[0], SUMMARY)
        said[task.task_id] = end
        return row
    row["handed_on_at"] = _handed_on(task)
    if task.current_assignment is None and task.assignments:
        last = task.assignments[-1].terminal_event
        if last is not None and last.event == "expired":
            row["expired_at"] = last.occurred_at
    if task.state == "blocked":
        blocks = _blocks_since_it_went_on(task)
        if blocks:
            said[task.task_id] = blocks[-1]  # the newest says why, the first since when
            row["blocked_since"] = blocks[0].occurred_at
            row["blocked_reason"] = shortened(words_of(blocks[-1])[0], SUMMARY)
    return row


def recap(conn: sqlite3.Connection, *, fleet_uid: str, since: str, names_of) -> tuple[dict, dict, tuple]:
    """The five sections and their totals. ``since`` is an ``instant_key``; an ending counts by the time it was
    recorded with. Ends come newest first, open and blocked tasks oldest first. ``names_of`` gives the names of the
    holders' uids. A task the record cannot resolve has no state and stands in no section, as in `task list`. Also
    returns, by task ID, the event whose words a line shows, and the team's issues. The caller owns the snapshot."""
    sections: dict[str, list] = {name: [] for name in SECTIONS}
    snapshot = read_tasks(conn, fleet_uid=fleet_uid)
    for task in snapshot.tasks:
        end = task.terminal_event
        if end is not None:
            at = instant_key(end.occurred_at)
            if at is not None and at >= since:
                sections[_ENDED[task.state]].append((at, task))
        elif task.open:
            name = "blocked" if task.state == "blocked" else "open"
            sections[name].append((instant_key(task.occurred_at) or "", task))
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
    return out, said, snapshot.issues


def _flat(text: str) -> str:
    return visible(" ".join(text.split()))


def _times():
    """Writes a recorded time short, to the minute or to the day, in this computer's zone; else as recorded."""
    from .plain_words import local_zone

    try:
        zone = local_zone()
    except (OSError, ValueError):
        zone = timezone.utc

    def at(recorded: str, form: str = "%m-%d %H:%M") -> str:
        key = instant_key(recorded)
        if key:
            try:
                return datetime.fromisoformat(key.replace("Z", "+00:00")).astimezone(zone).strftime(form)
            except OverflowError:  # year 9999 or 1, where the zone's own time falls outside the calendar
                pass
        return visible(recorded)

    return at


def _columns(rows: list) -> list[str]:
    """Each row's cells two spaces apart under one another, the last cell unpadded."""
    widths = [max((len(cell) for cell in column if len(cell) <= _COLUMN), default=0)
              for column in list(zip(*rows))[:-1]]
    return [("  " + "  ".join([*(cell.ljust(width) for cell, width in zip(row, widths)), row[-1]])).rstrip()
            for row in rows]


def lines(data: dict, said: dict, *, one_line, command) -> tuple[str, ...]:
    """What a person reads: every recorded text on one line, with its control characters written out. ``command``
    writes a command about this team from its words, whole, for a heading to name."""
    totals, at = data["totals"], _times()

    def day(recorded: str) -> str:
        return at(recorded, "%m-%d")

    head = f"recap of {_flat(data['fleet'])} since {at(data['since'])}"
    starts = data["record_starts"]
    begins = ((f"the record begins {at(starts)}: nothing before that is here",)
              if starts is not None and starts > data["since"] else ())
    if not any(totals.values()):
        return (f"{head}: nothing finished, failed or withdrawn, and nothing open.", *begins)

    def words(row) -> str:
        return one_line(said[row["task_id"]]) if row["task_id"] in said else ""

    def who(row) -> str:
        if row["holder"] is not None:
            moved = "" if row["handed_on_at"] is None else f" (handed on {day(row['handed_on_at'])})"
            return _flat(row["holder"]) + moved
        if row["expired_at"] is not None:
            return f"nobody (its assignment expired {day(row['expired_at'])})"
        return "nobody"

    def heading(name: str, total: int, shown: int, which: str, lists: str, *words: str) -> str:
        more = "" if total <= shown else f", {which} {shown}; {lists}: {command('task', 'list', *words)}"
        return f"{name} ({total}{more})"

    finished = [(at(row["ended_at"]), _flat(row["title"]),
                 " ".join(map(_flat, row["pr_urls"])) or "no pull request on record") for row in data["finished"]]
    stopped = [(f"blocked since {day(row['blocked_since'])}" if row["blocked_since"] else "blocked",
                _flat(row["title"]), f"{who(row)}: {words(row)}") for row in data["blocked"]]
    stopped += [(f"{name} {day(row['ended_at'])}", _flat(row["title"]), words(row))
                for name in ("failed", "withdrawn") for row in data[name]]
    opened = [(f"since {day(row['admitted_at'])}", _flat(row["title"]), who(row)) for row in data["open"]]
    return (head, *begins,
            heading("finished", totals["finished"], len(finished), "newest", "all",
                    "--state", "completed", "--since", data["since"]), *_columns(finished),
            heading("blocked, failed or withdrawn", sum(totals[n] for n in ("blocked", "failed", "withdrawn")),
                    len(stopped), "showing", "every task", "--state", "all"), *_columns(stopped),
            heading("open", totals["open"], len(opened), "oldest", "with the blocked ones"), *_columns(opened))
