"""Read-only bot work projection of the canonical fleet Task snapshot."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from .plane.queries import TERMINAL_TASK_EVENTS
from .task_state import _ACTIVITY, TASK_EMITTER, Task, TaskIssue, TaskSnapshot, read_tasks

#: The bots' assignments that no end before ``floor`` closed. An end of a producer the reducer doesn't know
#: closes nothing there, so it hides nothing here either.
_TOUCHING_SQL = (
    "SELECT a.assignment_id, a.work_item_id FROM assignments a INDEXED BY idx_assignments_assignee"
    " WHERE a.assignee_uid IN (SELECT value FROM json_each(:bots)) AND a.fleet_uid = :fleet"
    " AND NOT EXISTS (SELECT 1 FROM events t INDEXED BY idx_events_task_assignment"
    " WHERE t.kind = 'task' AND t.assignment_id = a.assignment_id AND t.occurred_at < :floor"
    " AND t.event IN (SELECT value FROM json_each(:ends))"
    " AND (t.emitter = :tasks OR substr(t.emitter, 1, 17) <> 'claudlobby.tasks.'))")


@dataclass(frozen=True)
class CurrentWork:
    task_id: str
    assignment_id: str
    title: str
    state: str


#: How a bot's open assignments rank for its current task (#2179): the one it
#: is working on, then one it is blocked on, then one recorded but not yet
#: taken up. Within a state, the latest transition comes first.
_STATE_ORDER = {"active": 0, "blocked": 1, "assigned": 2}


@dataclass(frozen=True)
class BotWork:
    assignments: tuple[CurrentWork, ...] = ()
    last_completed: str | None = None
    unavailable: str = ""
    #: The bot's one identity in the record and when it was first seen there; None while ``unavailable`` says why.
    actor_uid: str | None = None
    first_seen: str | None = None

    @property
    def current_task(self) -> str | None:
        """The first open assignment's title, in ``read_fleet_work``'s order."""
        return self.assignments[0].title if self.assignments and not self.unavailable else None

    @property
    def open_assignments(self) -> int | None:
        """How many assignments are open, so a reader can see when
        ``current_task`` is one of several (#2179). None when the work itself
        is unavailable: unknown, not zero."""
        return None if self.unavailable else len(self.assignments)

    @property
    def blocked(self) -> bool:
        return (not self.unavailable and bool(self.assignments)
                and all(a.state == "blocked" for a in self.assignments))


@dataclass(frozen=True)
class FleetWork:
    bots: dict[str, BotWork]
    issues: tuple[TaskIssue, ...]
    tasks: tuple[Task, ...] = ()


def _read_since(conn: sqlite3.Connection, *, fleet_uid: str, bot_uids: set[str], since: datetime) -> TaskSnapshot:
    """Only the tasks with an assignment of these bots that was open after ``since``."""
    # Rows keep the offset they were written with, and an offset is always less than a day.
    floor = (since - timedelta(days=1)).astimezone(timezone.utc).isoformat()[:19]
    rows = conn.execute(_TOUCHING_SQL, {"bots": json.dumps(sorted(bot_uids)), "fleet": fleet_uid, "floor": floor,
                                        "ends": json.dumps(TERMINAL_TASK_EVENTS), "tasks": TASK_EMITTER}).fetchall()
    snapshot = read_tasks(conn, fleet_uid=fleet_uid, task_ids={task_id for _, task_id in rows})
    known = {task.task_id for task in snapshot.tasks}
    lost = tuple(TaskIssue("dangling_assignment", task_id, assignment_id)
                 for assignment_id, task_id in rows if task_id not in known)
    return replace(snapshot, issues=snapshot.issues + lost)


def read_fleet_work(conn: sqlite3.Connection, *, fleet_uid: str, fleet: str,
                    bot_names: list[str], since: datetime | None = None) -> FleetWork:
    """Reduce once; resolve roster aliases without minting identities or owners.

    With *since* only the tasks these bots had open after that moment are read: the ones still open and the ones
    that ended since. A broken link in any other task is then not looked for. None reads the fleet's whole work.
    """
    own_snapshot = not conn.in_transaction
    if own_snapshot:
        conn.execute("BEGIN")
    uids: dict[str, set[str]] = {name.lower(): set() for name in bot_names}
    first_seen: dict[str, str] = {}
    prefix = f"bot:{fleet}/"
    try:
        for uid, alias, seen in conn.execute(
            "SELECT uid, alias, first_seen FROM identity_registry WHERE kind='actor'",
        ).fetchall():
            if alias.startswith(prefix):
                name = alias[len(prefix):].lower()
                if name in uids:
                    uids[name].add(uid)
                    first_seen[uid] = seen
        snapshot = (read_tasks(conn, fleet_uid=fleet_uid) if since is None else
                    _read_since(conn, fleet_uid=fleet_uid, bot_uids=set().union(*uids.values()), since=since))
    finally:
        if own_snapshot:
            conn.rollback()
    current: dict[str, list[tuple[tuple, CurrentWork]]] = {name: [] for name in bot_names}
    completed: dict[str, list[tuple[int, str, str]]] = {name: [] for name in bot_names}
    for task in snapshot.tasks:
        if task.blockers:
            continue
        assignment = task.current_assignment
        if task.open and assignment is not None:
            # The assignment's latest transition: its newest state-changing event
            # (accepted, progress, resumed, blocked_waiting), else its own record.
            # A manager's or the operator's act on the task (escalated, nudged) is
            # not the bot moving to it, and delivery is a communication, not a task
            # event, so neither counts. Ingest order is the Plane's ordering
            # authority, so no clock decides between two assignments.
            latest = max([assignment.ingest_seq, *(e.ingest_seq for e in assignment.history
                                                   if e.event in _ACTIVITY)])
            rank = (_STATE_ORDER.get(assignment.state, len(_STATE_ORDER)), -latest,
                    task.task_id, assignment.assignment_id)
            for name in bot_names:
                if assignment.assignee_uid in uids[name.lower()]:
                    current[name].append((rank, CurrentWork(task.task_id, assignment.assignment_id,
                                                            task.title, assignment.state)))
        elif task.state == "completed" and task.terminal_event is not None:
            for historical in task.assignments:
                if historical.assignment_id != task.terminal_event.assignment_id:
                    continue
                for name in bot_names:
                    if historical.assignee_uid in uids[name.lower()]:
                        completed[name].append((task.terminal_event.ingest_seq,
                                                task.task_id, task.title))
    bots = {}
    for name in bot_names:
        # By state, then latest transition; the ids only make a tie deterministic.
        # It used to be the ids alone, so the pick was the lowest random id (#2179).
        ordered = tuple(work for _rank, work in sorted(current[name], key=lambda rw: rw[0]))
        recent = max(completed[name]) if completed[name] else None
        identity_count = len(uids[name.lower()])
        unavailable = (
            f"no actor identity for bot:{fleet}/{name}" if identity_count == 0 else
            f"multiple actor identities for bot:{fleet}/{name}" if identity_count > 1 else
            "Task snapshot has unresolved blocking issues" if snapshot.blockers else ""
        )
        uid = next(iter(uids[name.lower()])) if not unavailable else None
        bots[name] = BotWork(ordered, recent[2] if recent and not unavailable else None,
                             unavailable, uid, first_seen.get(uid))
    return FleetWork(bots, snapshot.issues, snapshot.tasks)
