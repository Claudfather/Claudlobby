"""Who got a fleet's work: what each bot was given in a window, how it ended, and how long the bot had none.

The tasks come from ``read_fleet_work(since=...)`` and the task reducer says how each assignment ended; nothing
here reads the record. Two rules decide who is credited:

- A task that a bot gives itself is its ``own``, not work it got. A manager takes a task over to close it, and
  that last step leaves the credit with the bot that had the task before.
- A task that went on to somebody else after a bot had it is ``passed_on`` for that bot. So when an engineer's
  task goes to a reviewer and the manager then closes it, the reviewer ``finished`` it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from .plane.time import instant_key
from .task_state import Assignment, Task, TaskStateError
from .task_work_queries import BotWork, FleetWork

WINDOWS = {"24h": timedelta(hours=24), "7d": timedelta(days=7)}
#: What one read has to cover to answer every window.
LONGEST = max(WINDOWS.values())

#: How the JSON says what its numbers count.
MEANING = (
    "got: tasks somebody else gave the bot in the window, each time counted. finished, passed_on, given_back, "
    "failed and taken_back: how such an assignment ended in the window. finished belongs to the last bot before "
    "the manager closed the task. own: tasks the bot gave itself. median_secs_to_end runs from the assignment to "
    "its end, taken_back left out. null is unknown, never 0."
)


@dataclass(frozen=True)
class WorkShare:
    """One bot's work in one window. Every field is None when the record can't answer for the bot."""

    got: int | None = None
    finished: int | None = None
    passed_on: int | None = None
    given_back: int | None = None
    failed: int | None = None
    taken_back: int | None = None
    own: int | None = None
    #: None also when nothing ended that counts.
    median_secs_to_end: float | None = None
    secs_without_open_work: float | None = None
    #: How much of the window the bot was already in the record.
    secs_counted: float | None = None


def _at(text: str) -> datetime:
    key = instant_key(text)
    if key is None:
        raise TaskStateError("a task record has a time that can't be read")
    return datetime.fromisoformat(key.replace("Z", "+00:00"))


def _own(assignment: Assignment) -> bool:
    return assignment.assignee_uid == assignment.assigned_by_uid


def how_it_ended(task: Task, assignment: Assignment) -> str:
    """The ``WorkShare`` field that counts this ended assignment."""
    event = assignment.terminal_event.event
    if event == "reassigned":
        if any(later.ingest_seq > assignment.ingest_seq and not _own(later) for later in task.assignments):
            return "passed_on"
        event = task.state  # the manager took it over: the task's own end decides
    return {"completed": "finished", "failed": "failed",
            "returned_blocked": "given_back", "rejected": "given_back"}.get(event, "taken_back")


def _covered_secs(spans: list[tuple[datetime, datetime]], begin: datetime, end: datetime) -> float:
    """How much of ``begin`` to ``end`` the spans cover, an overlap counted once."""
    covered, reached = 0.0, begin
    for given, ended in sorted(spans):
        given, ended = max(given, reached), min(ended, end)
        if ended > given:
            covered += (ended - given).total_seconds()
            reached = ended
    return covered


def _share(tasks: tuple[Task, ...], bot: BotWork, *, start: datetime, now: datetime) -> WorkShare:
    counts = dict.fromkeys(("got", "finished", "passed_on", "given_back", "failed", "taken_back", "own"), 0)
    to_end: list[float] = []
    spans: list[tuple[datetime, datetime]] = []
    for task in tasks:
        for assignment in task.assignments:
            if assignment.assignee_uid != bot.actor_uid:
                continue
            given = _at(assignment.occurred_at)
            ended = _at(assignment.terminal_event.occurred_at) if assignment.terminal_event else None
            spans.append((given, ended or now))
            if _own(assignment):
                counts["own"] += given >= start
                continue
            counts["got"] += given >= start
            if ended is not None and ended >= start:
                how = how_it_ended(task, assignment)
                counts[how] += 1
                if how != "taken_back":
                    to_end.append(max(0.0, (ended - given).total_seconds()))
    # A bot that joined inside the window had no chance to get work before that.
    first_seen = instant_key(bot.first_seen)
    begin = start if first_seen is None else max(start, min([_at(first_seen), *(given for given, _ in spans)]))
    counted = max(0.0, (now - begin).total_seconds())
    return WorkShare(**counts, median_secs_to_end=median(to_end) if to_end else None,
                     secs_without_open_work=counted - _covered_secs(spans, begin, now), secs_counted=counted)


def work_shares(work: FleetWork, now: datetime) -> dict[str, dict[str, WorkShare]]:
    """Each bot's share for each window, from one ``read_fleet_work(since=now - LONGEST)``."""
    return {name: {window: WorkShare() if bot.unavailable else _share(work.tasks, bot, start=now - span, now=now)
                   for window, span in WINDOWS.items()}
            for name, bot in work.bots.items()}
