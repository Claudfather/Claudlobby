"""Who got a fleet's work: what each bot was given in a window, how it ended, and how long the bot had none.

The tasks come from ``read_fleet_work(since=...)`` and the task reducer says how each assignment ended; nothing
here reads the record. Two rules decide who is credited:

- A task that a bot gives itself is its ``own``, not work it got. A manager takes a task over to close it, and
  that last step leaves the credit with the bot that had the task before.
- A task that went on to another bot after a bot had it is ``passed_on`` for that bot. So when an engineer's
  task goes to a reviewer and the manager then closes it, the reviewer ``finished`` it. Handed on to the bot that
  already has it, a task stays one piece of work.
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
    "got: tasks somebody else gave the bot in the window, each time counted; handed on to the bot that already has "
    "it, a task counts once. finished, passed_on, given_back, failed and taken_back: how such an assignment ended "
    "in the window, also one from before it, so they need not add up to got. finished belongs to the last bot "
    "before the manager closed the task. own: tasks the bot gave itself. median_secs_to_end runs from the "
    "assignment to its end, taken_back left out. null is unknown, never 0; for median_secs_to_end it can also say "
    "that nothing ended. got_nothing leaves out the manager, who hands the work out."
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


@dataclass(frozen=True)
class _Piece:
    """What one bot had of a task without a break: its first assignment and its last, mostly the same one."""

    first: Assignment
    last: Assignment

    @property
    def bot(self) -> str:
        return self.first.assignee_uid

    @property
    def own(self) -> bool:
        return self.first.assignee_uid == self.first.assigned_by_uid


def _pieces(task: Task) -> list[_Piece]:
    pieces: list[_Piece] = []
    for assignment in task.assignments:
        before = pieces[-1] if pieces else None
        end = before.last.terminal_event if before else None
        if end and end.event == "reassigned" and before.bot == assignment.assignee_uid:
            pieces[-1] = _Piece(before.first, assignment)
        else:
            pieces.append(_Piece(assignment, assignment))
    return pieces


def _how_it_ended(task: Task, piece: _Piece, later: list[_Piece]) -> str:
    """The ``WorkShare`` field that counts this ended piece."""
    event = piece.last.terminal_event.event
    if event == "reassigned":
        next_bot = next((after.bot for after in later if not after.own), None)
        if next_bot is not None:  # the same bot again: the manager had taken it over in between
            return "passed_on" if next_bot != piece.bot else "taken_back"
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
        pieces = _pieces(task)
        for n, piece in enumerate(pieces, 1):
            if piece.bot != bot.actor_uid:
                continue
            given = _at(piece.first.occurred_at)
            ended = _at(piece.last.terminal_event.occurred_at) if piece.last.terminal_event else None
            spans.append((given, ended or now))
            if piece.own:
                counts["own"] += given >= start
                continue
            counts["got"] += given >= start
            if ended is not None and ended >= start:
                how = _how_it_ended(task, piece, pieces[n:])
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
