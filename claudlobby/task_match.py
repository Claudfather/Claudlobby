"""Which of a task's recorded texts hold the words of `task list --match`.

The texts are the title, the request, and what the task's own events say: reports, questions and reasons. A person's
answer to a question, a comment, delivered instructions, and the reasons of a move or a permission are not among those
events, so they are not searched."""

from __future__ import annotations

import json
import unicodedata

from .task_state import TASK_EMITTER, Task

#: The events that the task commands never record without a reason.
_ALWAYS_SAY_WHY = frozenset({"cancelled", "nudged", "reassigned", "deadline_changed"})
_PLACES = {"title": "the title", "request": "the request", "report": "a report", "question": "a question",
           "reason": "a reason"}


def fold(text: str) -> str:
    """``text`` as the search compares it: large and small letters alike, and a letter written as one sign like the
    same letter written as letter plus accent."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def words_in(text: str) -> tuple[str, ...]:
    return tuple(fold(text).split())


def _events(task: Task):
    """Every event `task show` prints for the task, once each, newest first."""
    found = [*task.history, task.terminal_event]
    for assignment in task.assignments:
        found += [*assignment.history, assignment.terminal_event]
    events = {event.event_id: event for event in found if event is not None}
    return sorted(events.values(), key=lambda event: (event.ingest_seq, event.event_id), reverse=True)


def _detail(event) -> dict:
    try:
        detail = json.loads(event.detail) if event.detail else {}
    except (TypeError, ValueError):
        return {}
    return detail if isinstance(detail, dict) else {}


def _reported(event) -> bool:
    return event.emitter == TASK_EMITTER and (event.source_ref or "").startswith("report:")


def _texts(task: Task):
    """Each searched text of the task: where it stands, when it was recorded, and the text."""
    yield "title", None, task.title
    yield "request", None, task.body
    for event in _events(task):
        detail = _detail(event)
        for key in ("question", "summary", "reason"):
            if isinstance(text := detail.get(key), str):
                where = ("question" if key == "question" else
                         "report" if key == "summary" or _reported(event) else "reason")
                yield where, event.occurred_at, text


def places(task: Task, words: tuple[str, ...]) -> list[dict]:
    """The texts that hold any of ``words``, when the task's texts hold every one of them; else nothing."""
    missing, found = set(words), []
    for where, at, text in _texts(task):
        folded = fold(text or "")
        if here := [word for word in words if word in folded]:
            missing.difference_update(here)
            found.append({"in": where, "at": at})
    return [] if missing else found


def has_unkept(task: Task) -> bool:
    """Does the task have an event that was recorded with words which the record does not keep?"""
    for event in _events(task):
        if event.emitter != TASK_EMITTER:
            continue
        if _reported(event):
            keys = ("summary", "reason")
        elif event.event == "escalated":
            keys = ("question",)
        elif event.event in _ALWAYS_SAY_WHY:
            keys = ("reason",)
        else:
            continue
        detail = _detail(event)
        if not any(isinstance(detail.get(key), str) for key in keys):
            return True
    return False


def told(found: list[dict], day) -> str:
    """The places as the end of a list line: at most three, then how many more. ``day`` writes a recorded time."""
    said = list(dict.fromkeys("in " + _PLACES[one["in"]] + (f", {day(one['at'])}" if one["at"] else "")
                              for one in found))
    more = len(said) - 3
    return "; ".join(said[:3]) + (f" and {more} more" if more > 0 else "")
